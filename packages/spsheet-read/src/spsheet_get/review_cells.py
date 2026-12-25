"""Human-reviewed selection of values from Google Sheets.

A desktop screen on which a person looks at sheet cells and chooses which
values may be handed to an AI. Supports automatic loading of known targets,
A1 range input (single, rectangular, rows, columns, multi-range), full sheet /
row / column selection with asynchronous batch loading, one-shortcut adoption of
AI proposals, undo/redo, right-click actions, and a searchable final confirmation.
"""

from __future__ import annotations

import heapq
import json
import re
import sys
import tkinter as tk
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from spsheet_core import access, google, outcome, projects, require_person, task_shell
from spsheet_core import column as column_label
from spsheet_core import review_style as ui
from spsheet_core.review_style import ThreadWorker

from . import cell_exports, cell_search, review_cells_logic, structure
from .cell_args import SEARCH_MODES, Suggestion, build_parser, extract_spreadsheet_id, group_name, suggestion_from_args
from .cell_fetch import fetch_book_sheets, fetch_candidates
from .cell_grid import GridView
from .cell_search_panel import (
    MAX_DISPLAY_MATCHES,
    SearchRun,
    normalize_search_suggestions,
    result_ranges,
)
from .cell_selection import (
    DEFAULT_GROUP,
    TILE_COLS,
    TILE_ROWS,
    Candidate,
    CellRange,
    SelectionStore,
    SheetInfo,
    approved_payload,
    cell,
    parse_user_ranges,
    proposal_group_targets,
    proposal_keys,
)

DETAIL_HINT = "橙枠＝選択範囲　✓＝追加済み　〈〉＝仮名化済み（未追加は共有されません）"

LARGE_LOAD_CONFIRM = 12_000  # ask before fetching more than this many unread cells in one bulk action
MAX_UNDO = 50
MAX_UNDO_ENTRIES = 50_000  # cap total stored delta entries across the undo stack
TYPE_LABELS = {"blank": "空欄", "string": "文字列", "number": "数値", "boolean": "真偽値"}
SOURCE_LABELS = {
    "formula": "数式の計算結果",
    "input": "直接入力",
    "calculated": "計算結果（配列等）",
    "blank": "空欄",
}


NEW_GROUP = "＋ 新しい名前…"


class ConfirmDialog(tk.Toplevel):
    """Final check: exact values that will be shared or written, with search/filter and sheet summary."""

    PAGE_SIZE = 200
    FILTER_DELAY_MS = 150
    _filter_job = None
    _filter_tails = None

    def __init__(
        self,
        parent,
        candidates,
        masked_count: int = 0,
        *,
        originals=None,
        groups=None,
        share=False,
        project_name: str = "",
        comparison="",
        spreadsheet_id: str = "",
        book_title: str = "",
        destination_hint: str = "",
        mask_sheet_names: bool = False,
        sheet_labels=None,
        sheet_name_choice: bool = False,
    ):
        super().__init__(parent)
        self.title("共有する値の最終確認" if share else "保存する値の最終確認")
        ui.prepare_modal(self)
        self.result = False
        self.candidates = tuple(candidates)
        self.sheet_labels = sheet_labels or {}
        self._masked_labels = self.sheet_labels
        self._masked_count = masked_count
        self._sheet_name_choice = bool(share and sheet_name_choice)
        self.include_sheet_names = False
        self.sheet_name_var = None
        self.info_text = None
        self._info_lines: list[str] = []
        self._sheet_note_index = None
        self.groups = dict(groups or {})
        self.value_label = "共有する値" if share else "保存する値"
        ui.fit_window(self, 960, 720, min_width=640, min_height=480)

        frame = ttk.Frame(self, padding=(18, 12))
        frame.pack(fill="both", expand=True)
        step_labels = ("セルを選択", "共有内容を確認", "完了") if share else ("セルを選択", "保存内容を確認", "結果")
        ui.steps(frame, 2, labels=step_labels)

        # Pack bottom footer first so action buttons remain visible.
        specs = [{"key": "back", "text": "戻って選び直す", "command": self._cancel, "pack": {"side": "left"}}]
        if share:
            specs.append(
                {
                    "key": "share",
                    "text": "この内容をAIに共有",
                    "style": "Primary.TButton",
                    "command": lambda: self._accept("share"),
                    "pack": {"side": "right"},
                }
            )
            specs.append(
                {
                    "key": "private",
                    "text": "保存のみ",
                    "command": lambda: self._accept("private"),
                    "pack": {"side": "right", "padx": 8},
                }
            )
        else:
            specs.append(
                {
                    "text": "保存先を選ぶ…",
                    "style": "Primary.TButton",
                    "command": self._accept,
                    "pack": {"side": "right"},
                }
            )
        _buttons_row, buttons = ui.button_row(frame, specs, side="bottom", fill="x", pady=(10, 0))
        ui.divider(frame, side="bottom", pady=(8, 0))
        if share:
            ui.tooltip(buttons["share"], "絞り込みやページ切替に関わらず，全件をAIに共有します．")
            ui.tooltip(buttons["private"], "個人用フォルダに保存し，AIには共有しません．")

        # Details panel above footer
        details = ttk.Frame(frame)
        details.pack(side="bottom", fill="x", pady=(8, 0))
        if self._sheet_name_choice:
            self.sheet_name_var = tk.BooleanVar(self, value=False)
            sheet_name_check = ttk.Checkbutton(
                details,
                text="タブ名を今回だけ共有する",
                variable=self.sheet_name_var,
                command=self._sheet_name_toggled,
            )
            sheet_name_check.pack(anchor="w", pady=(0, 4))
            ui.tooltip(
                sheet_name_check, "オフでは仮名とタブIDで渡します．値の仮名化とは別で，「保存のみ」には影響しません．"
            )
        self.details = ui.text_box(details, readonly=True, height=3, wrap="word", scroll="y", padx=10, pady=6)
        self.details.configure(state="disabled")
        self.details.pack(fill="x")

        # Top header & summary
        heading = f"AIに共有するセル　{len(candidates)} 件" if share else f"保存するセル　{len(candidates)} 件"
        head_row = ttk.Frame(frame)
        head_row.pack(fill="x")
        ttk.Label(head_row, text=heading, style="Subtitle.TLabel").pack(side="left")
        ttk.Label(head_row, text="絞り込みは表示のみ（確定は全件）", style="Hint.TLabel").pack(side="right")

        sheet_summary = self._sheet_summary()

        info_lines = [self._count_text() + (f"　（{sheet_summary}）" if sheet_summary else "")]
        if comparison:
            info_lines.append(comparison)
        if share:
            target_parts = []
            if project_name:
                target_parts.append(f"案件 {project_name}")
            if book_title:
                target_parts.append(f"ファイル {book_title}")
            if target_parts:
                info_lines.append("　｜　".join(target_parts))
            location_parts = []
            if spreadsheet_id:
                location_parts.append(f"ID {spreadsheet_id}")
            if destination_hint:
                location_parts.append(f"保存先 {destination_hint}")
            if location_parts:
                info_lines.append("　｜　".join(location_parts))
            if mask_sheet_names or self._sheet_name_choice:
                if self._sheet_name_choice:
                    self._sheet_note_index = len(info_lines)
                info_lines.append("シートの仮名とタブIDで渡します．")
        info_lines.append(
            "タブID・位置・観測期間・値の種類・由来・表示も含みます．"
            if share
            else "タブID・位置・観測期間・値の種類・由来・表示も保存します．"
        )
        self._info_lines = info_lines
        summary = ttk.Frame(frame)
        summary.pack(fill="x", pady=(2, 8))
        info = self.info_text = ui.text_box(
            summary,
            readonly=True,
            bg=ui.PAPER,
            border=False,
            wrap="word",
            scroll="y",
            padx=0,
            pady=0,
            height=min(6, len(info_lines)),
        )
        info.configure(foreground=ui.MUTED)
        info.insert("1.0", "\n".join(info_lines))
        info.configure(state="disabled")
        info.bind("<Configure>", self._fit_info_text, add="+")
        info.pack(fill="x", expand=True)

        # Search & filter bar
        filter_bar = ttk.Frame(frame)
        filter_bar.pack(fill="x", pady=(0, 4))
        filter_label = ttk.Label(filter_bar, text="絞り込み", style="Hint.TLabel")
        filter_label.pack(side="left")
        self.filter_text = tk.StringVar(self)
        filter_entry = ttk.Entry(filter_bar, textvariable=self.filter_text, width=22)
        filter_entry.pack(side="left", padx=(6, 10))
        for w in (filter_label, filter_entry):
            ui.tooltip(w, "表示だけを切り替えます．共有・保存されるのは選択した全件です．")
        self.prev = ttk.Button(filter_bar, text="前へ", command=lambda: self._page(-1))
        self.next = ttk.Button(filter_bar, text="次へ", command=lambda: self._page(1))
        self.next.pack(side="right")
        self.prev.pack(side="right")
        self.shown_label = ttk.Label(filter_bar, style="Hint.TLabel")
        self.shown_label.pack(side="right", padx=(0, 8))

        mode_bar = ttk.Frame(frame)
        mode_bar.pack(fill="x", pady=(0, 6))
        mode_label = ttk.Label(mode_bar, text="表示", style="Hint.TLabel")
        mode_label.pack(side="left", padx=(0, 6))
        # The strings left in the clear are what a person has to check before sharing.
        strings = share and any(
            c.value_type == "string" and not self.groups.get(SelectionStore.key(c)) for c in self.candidates
        )
        self.filter_mode = tk.StringVar(self, value="元の文字列（重複なし）" if strings else "すべて")
        self.filter_mode_group, self.filter_mode_buttons = ui.segmented_choice(
            mode_bar,
            self.filter_mode,
            ("すべて", "元の値のみ", "仮名化のみ", "元の文字列（重複なし）", "元の数値（重複なし）"),
            command=self._populate,
        )
        self.filter_mode_group.pack(side="left")
        ui.tooltip(mode_label, "表示だけを切り替えます．共有・保存されるのは選択した全件です．")

        # Table
        table_frame = ttk.Frame(frame)
        table_frame.pack(side="top", fill="both", expand=True)
        self.table = ui.treeview(
            table_frame,
            (
                ("sheet", "シート", 150, False, 56),
                ("cell", "セル", 72, False, 56),
                ("value", self.value_label, 420, True, 56),
            ),
        )
        self.table.configure(style="Confirm.Treeview")
        self.table.tag_configure("masked", foreground=ui.OK_FG, background=ui.OK_BG)

        self.filter_text.trace_add("write", lambda *_: self._schedule_filter())
        self.table.bind("<<TreeviewSelect>>", self._show_details)
        self._populate()
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        ui.activate_modal(self, on_escape=lambda _e: self._cancel(), focus=self)

    def _count_text(self) -> str:
        # Numbers are named here because the table opens on the strings only.
        kinds = Counter(c.value_type for c in self.candidates if not self.groups.get(SelectionStore.key(c)))
        clear = "・".join(f"{TYPE_LABELS.get(kind, 'ほか')} {n}" for kind, n in kinds.most_common())
        return f"仮名 {self._masked_count} 件　／　元の値 {len(self.candidates) - self._masked_count} 件" + (
            f"（{clear}）" if clear else ""
        )

    def _sheet_summary(self) -> str:
        counts: dict[str, int] = {}
        for c in self.candidates:
            label = self.sheet_labels.get(c.sheet, c.sheet)
            counts[label] = counts.get(label, 0) + 1
        summary = "，".join(f"{review_cells_logic.one_line(name, 16)}: {n}件" for name, n in list(counts.items())[:3])
        if len(counts) > 3:
            summary += f" ほか{len(counts) - 3}シート"
        return summary

    def _sheet_name_toggled(self) -> None:
        self.include_sheet_names = bool(self.sheet_name_var.get())
        self.sheet_labels = {} if self.include_sheet_names else self._masked_labels
        sheet_summary = self._sheet_summary()
        self._info_lines[0] = self._count_text() + (f"　（{sheet_summary}）" if sheet_summary else "")
        if self._sheet_note_index is not None:
            self._info_lines[self._sheet_note_index] = (
                "実際のタブ名とタブIDで渡します．" if self.include_sheet_names else "シートの仮名とタブIDで渡します．"
            )
        if self.info_text is not None and self.info_text.winfo_exists():
            self.info_text.configure(state="normal")
            self.info_text.delete("1.0", "end")
            self.info_text.insert("1.0", "\n".join(self._info_lines))
            self.info_text.configure(state="disabled")
            self._fit_info_text()
        self._populate()

    def _fit_info_text(self, _event=None) -> None:
        info = self.info_text
        if info is None or not info.winfo_exists() or info.winfo_width() <= 1:
            return
        lines = info.count("1.0", "end", "displaylines", return_ints=True) or len(self._info_lines)
        height = min(6, max(1, lines))
        if int(info.cget("height")) != height:
            info.configure(height=height)

    def _schedule_filter(self) -> None:
        self._filter_job = ui.schedule_debounced(self, self._filter_job, self.FILTER_DELAY_MS, self._populate)

    def destroy(self) -> None:
        self._filter_job = ui.cancel_after(self, self._filter_job)
        super().destroy()

    def _populate(self) -> None:
        query = self.filter_text.get()
        mode = self.filter_mode.get()
        if not query.strip() and mode == "すべて":
            self.matches = range(len(self.candidates))
        else:
            if self._filter_tails is None:
                self._filter_tails = review_cells_logic.filter_tails(self.candidates, self.groups)
            self.matches = review_cells_logic.filtered_rows(
                self.candidates, self.groups, self._filter_tails, self.sheet_labels, query, mode
            )
        self.offset = 0
        self._page(0)

    def _page(self, step):
        self.offset += step * self.PAGE_SIZE
        end = min(len(self.matches), self.offset + self.PAGE_SIZE)
        self.prev.configure(state="normal" if self.offset else "disabled")
        self.next.configure(state="normal" if end < len(self.matches) else "disabled")
        self.table.delete(*self.table.get_children())
        for index in self.matches[self.offset : end]:
            candidate = self.candidates[index]
            group = self.groups.get(SelectionStore.key(candidate))
            val_str = review_cells_logic.stored_text(candidate)
            if group:
                val_str = "◆ " + val_str  # the selected row hides the pseudonym shading
            self.table.insert(
                "",
                "end",
                iid=str(index),
                tags=("masked",) if group else (),
                values=(
                    self.sheet_labels.get(candidate.sheet, candidate.sheet),
                    candidate.cell,
                    review_cells_logic.one_line(val_str, 300),
                ),
            )
        first = self.offset + 1 if end else 0
        self.shown_label.configure(text=f"表示 {first}–{end} / 該当 {len(self.matches)} 件")
        children = self.table.get_children()
        if children:
            self.table.selection_set(children[0])
            self.table.focus(children[0])
            self.table.see(children[0])
        self._show_details()

    def _show_details(self, _event=None) -> None:
        selected = self.table.selection()
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        if selected:
            index = int(selected[0])
            saved = self.candidates[index]
            label = self.sheet_labels.get(saved.sheet, saved.sheet)
            group = self.groups.get(SelectionStore.key(saved))
            note = f"\n仮名グループ　{group}" if group else ""
            self.details.insert(
                "1.0",
                f"{label}!{saved.cell}\n"
                f"{self.value_label}　{review_cells_logic.stored_text(saved)}　表示　{json.dumps(saved.display_value, ensure_ascii=False)}{note}",
            )
        self.details.configure(state="disabled")

    def _accept(self, action=True) -> None:
        self.result = action
        self.destroy()

    def _cancel(self) -> None:
        self.result = False
        self.destroy()

    def show(self) -> bool | str:
        self.wait_window(self)
        return self.result


class CommandDialog(tk.Toplevel):
    """After saving: where the file is and the command that merges it into the structure output."""

    def __init__(self, parent, saved: Path, count: int, command: str):
        super().__init__(parent)
        self.title("保存しました")
        ui.prepare_modal(self)
        ui.fit_window(self, 720, 345, min_width=560, min_height=320)
        frame = ttk.Frame(self, padding=(22, 16))
        frame.pack(fill="both", expand=True)
        ui.steps(frame, 3)
        ttk.Label(frame, text=f"{count} 件のセルを保存しました", style="Title.TLabel").pack(anchor="w", pady=(12, 5))
        message = "手動保存しました．AIへの共有は依頼画面から行います．"
        ttk.Label(frame, text=message, wraplength=ui.px(frame, 490)).pack(anchor="w")
        path = ttk.Entry(frame)
        path.insert(0, str(saved))
        path.configure(state="readonly")
        path.pack(fill="x", pady=(16, 10))
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        ttk.Button(actions, text="保存先をコピー", command=lambda: self._copy(str(saved))).pack(side="left")
        self.feedback = ttk.Label(actions, style="Status.TLabel", wraplength=ui.px(actions, 260))
        self.feedback.pack(side="left", padx=10)
        ui.divider(frame, pady=(18, 8))
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="閉じる", command=self.destroy).pack(side="right")
        self.more = ttk.Button(frame, text="＋  構造の取得結果と統合する手順", command=self.toggle_commands)
        self.more.pack(anchor="w")
        self.commands = ttk.Frame(frame)
        ttk.Label(
            self.commands,
            text="プロジェクトのフォルダで 1 を実行し，成功したら 2 で共有内容を確認します．",
            wraplength=ui.px(self.commands, 480),
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(4, 6))
        review = f"uv run --locked --no-sync spsheet-read review-output {review_cells_logic.quoted(review_cells_logic.merged_path(saved))} --all"
        for label, line in (("1．統合コマンドをコピー", command), ("2．確認コマンドをコピー", review)):
            row = ttk.Frame(self.commands)
            row.pack(fill="x", pady=3)
            ttk.Button(row, text=label, command=lambda value=line: self._copy(value)).pack(side="left")
            entry = ttk.Entry(row)
            entry.insert(0, line)
            entry.configure(state="readonly")
            entry.pack(side="left", fill="x", expand=True, padx=(6, 0))
        ui.activate_modal(self, on_escape=lambda _e: self.destroy())

    def toggle_commands(self):
        if self.commands.winfo_manager():
            self.commands.pack_forget()
            self.more.configure(text="＋  構造の取得結果と統合する手順")
            min_height = 320
        else:
            self.commands.pack(fill="x")
            self.more.configure(text="－  統合の手順を閉じる")
            min_height = 430
        self.update_idletasks()
        ui.fit_window(
            self,
            self.winfo_width(),
            self.winfo_reqheight() + 16,
            min_width=ui.px(self, 560),
            min_height=ui.px(self, min_height),
            measured=True,
        )

    def _copy(self, command: str) -> None:
        if not ui.copy_text(self, command):
            self.feedback.configure(text="コピーできませんでした．文字を選択してコピーしてください．")
            return
        self.feedback.configure(text="コピーしました")


class CellReview:
    fetch_delay = 120  # ms to wait after the last scroll before reading the cells now in view
    ignore_proposed_masks = False
    ignore_masks_button: ttk.Button | None = None
    # Initial state. Widgets stay None until built, so layout and close paths can run at any time.
    # Set by refresh_search_suggestions(), which respects active_suggestion():
    # proposals for another spreadsheet stay out.
    _search_views = ()
    _search_runs: dict[int, SearchRun] | None = None
    _search_token = None
    _manual_search_open = False
    _search_active = 0
    _search_results_run = None
    _search_results_generation = None
    _search_results_truncated = False
    _resolved_suggestion: Suggestion | None = None
    _proposal_reason = ""
    _search_window = None
    _search_window_body = None
    _search_launch_button = None
    _include_sheet_names = False
    book_title = ""
    fetching = False
    view_timer = None
    submit_timer = None
    _layout_idle = None
    client = None
    current: SheetInfo | None = None
    request_id = 0
    read_epoch = ""
    loading_epoch = None
    saved_keys: frozenset = frozenset()
    release: tuple[dict, str | None] | None = None
    unsaved_at_close = 0
    _badges: tuple = ()
    _batch_job: dict | None = None
    _selection_job: dict | None = None
    _batch_token = 0
    _screen_closing = False
    _committed = False
    _cancelling = False
    description_box = None
    description_wrap = None
    reason_panel = None
    _layout_host = None
    _layout_card = None
    _header_title = None
    _steps_bar = None
    _compact_id_var = None
    _compact_id_label = None
    project_label = None
    book_title_button = None
    viewport_label = None
    detail_label = None
    detail_key = None
    failed_box = None
    loading_box = None
    retry_id = None
    load_failure_reason = None
    _short = False
    root = None
    project = None
    proposal = None
    grid = None
    detail_button = None
    notices_frame = None
    reason_button = None
    range_choices = None
    mask_scope = "added"
    detail_text = None
    book_title_label = None
    source = None
    _single_proposal_var = None
    store = None
    search_proposal = None
    _search_list = None
    _search_detail = None
    _search_results = None
    _search_results_active = True
    _search_editors = {}
    _search_status_var = None
    cancel_load_button = None
    _preview_labels = None
    mask_sheet_names = False
    sheet_name_choice = False
    pseudonyms = None
    pseudonyms_factory = None
    review_feedback = None
    pending_denials = frozenset()
    suggestion = None

    def __init__(
        self,
        root: tk.Tk | tk.Toplevel,
        client_factory=None,
        worker=None,
        suggestion: Suggestion | None = None,
        share: bool = False,
        on_title=None,
        *,
        mask_sheet_names: bool = False,
        pseudonyms=None,
        pseudonyms_factory=None,
        sheet_name_choice: bool = False,
    ):
        self.root = root
        self.suggestion = suggestion or Suggestion()
        self._search_runs = {}
        self._search_result_selection: dict[int, set] = {}
        self.on_title = on_title
        self.mask_sheet_names = mask_sheet_names
        self.sheet_name_choice = sheet_name_choice
        self.pseudonyms = pseudonyms
        self.pseudonyms_factory = pseudonyms_factory
        self.client_factory = client_factory or google.reader
        self.worker = worker or ThreadWorker(root)
        self.store = SelectionStore()
        self.sheets: list[SheetInfo] = []
        self.saves: list[tuple[str, frozenset]] = []
        self.share = share
        self.target_label = "共有対象" if share else "保存対象"
        self._undo_stack: list = []
        self._redo_stack: list = []
        self._prefetch_queue: list[CellRange] = []

        self.id_text = tk.StringVar(root)
        self.range_text = tk.StringVar(root)
        self.mask_scope = tk.StringVar(root, value="added")
        self.viewport_text = tk.StringVar(root, value="表示範囲 —")
        self.status = tk.StringVar(
            root,
            value=(
                "選んだセルだけ共有します．確定するまでAIに渡りません．"
                if share
                else "選んだセルを保存します．確定するまで保存されません．"
            ),
        )
        self.count_text = tk.StringVar(root, value="共有対象 0 件" if share else "保存対象 0 件")
        self.detail_text = tk.StringVar(root, value="")
        self._build()

    # --- layout ----------------------------------------------------------
    def _build(self) -> None:
        root = self.root
        self.project = self.suggestion.project
        root.title("スプレッドシートのセル確認" + (f"  |  {self.project.name}" if self.project else ""))
        ui.configure(root)
        ui.fit_window(root, 1280, 820, min_width=800, min_height=550, roomy=True)
        outer = ttk.Frame(root, padding=(16, 10))
        outer.pack(fill="both", expand=True)
        outer.bind("<Destroy>", lambda event: self._screen_destroyed() if event.widget is outer else None)
        # Sharing is a confirmation screen: the common header, options and decisions frame the cell picker.
        layout = None
        strong = "Strong.TLabel"
        if self.share:
            from spsheet_core import review_frame

            layout = review_frame.build(
                outer,
                "AIに共有するセルを確認",
                [(f"案件　{self.project.name}", "CardStrong.TLabel")] if self.project else (),
            )
            outer, strong = layout.body, "CardStrong.TLabel"
            self._layout_card = layout.card
            self._header_title = layout.title_widget
            self._compact_id_var = tk.StringVar(root, value="")
            self._compact_id_label = ttk.Label(
                layout.header, textvariable=self._compact_id_var, style="CardStrong.TLabel", cursor="hand2"
            )
            self._compact_id_label.bind("<Button-1>", lambda _e: self._show_book_title())

        step_labels = (
            ("セルを選択", "共有内容を確認", "完了") if self.share else ("セルを選択", "保存内容を確認", "結果")
        )
        _steps_before = set(outer.winfo_children())
        ui.steps(outer, 1, labels=step_labels)
        _steps_new = [child for child in outer.winfo_children() if child not in _steps_before]
        self._steps_bar = _steps_new[0] if _steps_new else None

        # Source bar
        self.source = ttk.Frame(layout.card, style="CardRow.TFrame") if layout else ttk.Frame(outer)
        self.source.pack(fill="x", pady=(2, 0) if layout else (0, 8))
        if self.project and not layout:
            self.project_label = ttk.Label(
                self.source,
                text=f"案件　{review_cells_logic.one_line(self.project.name, 12)}",
                style="Strong.TLabel",
                wraplength=ui.px(self.source, 220),
            )
            self.project_label.pack(side="left", padx=(0, 12))
        self.source_label = ttk.Label(self.source, text="URL または ID", style=strong)
        self.source_label.pack(side="left", padx=(0, 8))
        self.book_title_label = ttk.Label(
            self.source, text="", style=strong, wraplength=ui.px(self.source, 300), cursor="hand2"
        )
        self.book_title_label.bind("<Button-1>", lambda _e: self._show_book_title())
        self.book_title_button = ttk.Button(
            self.source, text="全文", style="Soft.TButton", command=self._show_book_title
        )
        self.id_entry = ttk.Entry(self.source, textvariable=self.id_text)
        self.id_entry.pack(side="left", fill="x", expand=True)
        self.source_button = ttk.Button(self.source, text="開く", command=self.on_id_submit)
        self.source_button.pack(side="right", padx=(8, 0))

        # Pack footer and notices first so a short window can never squeeze them out.
        if layout:
            footer = layout.footer
            self.save_button = review_frame.decisions(
                layout,
                on_decline=lambda: self.on_close(explicit=True),
                on_reject=self.choose_denials if self.suggestion.ranges else None,
                on_execute=self.save,
                execute_label="共有する",
                reject_effect="選んだ提案セルの位置を，AIが以後求め直さないよう記録します．",
            )["execute"]
            self.save_button.configure(state="disabled")
            ui.tooltip(
                self.save_button,
                ui.shortcut_label(self.root, "確認画面で実際に渡る値を点検してから共有します（{confirm}）．"),
            )
        else:
            footer = ttk.Frame(outer)
            footer.pack(side="bottom", fill="x", pady=(6, 0))
            ui.divider(outer, side="bottom", pady=(5, 0))
            self.save_button = ttk.Button(
                footer, text="保存内容を確認", style="Primary.TButton", command=self.save, state="disabled"
            )
            self.save_button.pack(side="right")
            ui.tooltip(self.save_button, ui.shortcut_label(self.root, "確認画面へ進みます（{confirm}）．"))
        clear_all_btn = ttk.Button(footer, text="全件除外", command=self.clear_all)
        clear_all_btn.pack(side="right", padx=(0, 6))
        ui.tooltip(
            clear_all_btn,
            ui.shortcut_label(
                self.root,
                "共有対象をすべて外します．提案セルは「見送り」（今回だけ渡さない）としてAIに伝わります．以後も求めさせない場合は「却下」ボタンを使います．「戻す」（{undo}）で戻せます．"
                if self.share
                else "保存対象をすべて外します．「戻す」（{undo}）で戻せます．",
            ),
        )
        shortcuts_btn = ttk.Button(footer, text="操作一覧", command=self.show_shortcuts)
        shortcuts_btn.pack(side="right", padx=(0, 6))
        ui.tooltip(shortcuts_btn, "キーボードとマウスの操作を表示します（F1）．")
        if layout:
            from spsheet_core.feedback import Feedback

            self.review_feedback = Feedback(
                layout.options, [f"提案 {i}" for i in range(1, len(self.suggestion.ranges) + 1)]
            )
        self.count_label = ttk.Label(footer, textvariable=self.count_text, style="Strong.TLabel")
        self.count_label.pack(side="left", padx=(10, 0) if layout else 0)

        notices = self.notices_frame = ttk.Frame(outer)
        notices.pack(side="bottom", fill="x")
        self.cancel_load_button = ttk.Button(
            notices, text="読み込み中止", style="Danger.TButton", command=self.cancel_batch_load
        )
        self.retry_button = ttk.Button(notices, text="再試行", command=self.retry, state="disabled")
        self.notice_label = status = ttk.Label(
            notices, textvariable=self.status, style="Status.TLabel", wraplength=ui.px(notices, 500)
        )
        status.pack(side="left", fill="x", expand=True)
        ui.wrap_to(status, notices, 8)

        # Independent AI request reason directly under the target card
        self.reason_panel = ttk.Frame(outer)
        # AI proposal panel
        self._build_suggestions(outer)
        self._build_search_suggestions(outer)

        # One A1 target for every operation. Navigation never commits a change.
        sel_bar = ttk.Frame(outer)
        sel_bar.pack(fill="x", pady=(0, 4))
        range_label = ttk.Label(sel_bar, text="選択範囲", style="Strong.TLabel")
        range_label.pack(side="left")
        self.range_entry = ttk.Entry(sel_bar, textvariable=self.range_text, width=7)
        self.range_entry.pack(side="left", fill="x", expand=True, padx=(6, 4))
        self.range_entry.bind("<Return>", lambda _e: self.goto_range_input())
        self.range_entry.bind("<Shift-Return>", lambda _e: self.select_range_input())
        self.range_entry.bind("<FocusIn>", lambda _e: self.range_entry.selection_range(0, "end"))
        range_tip = "A1形式で指定できます（例：D25，B:D，1:5，A1:B5, D1:D5，'別シート'!A1:C10）．Enter で移動，Shift+Enter で追加．"
        ui.tooltip(range_label, range_tip)
        ui.tooltip(self.range_entry, range_tip)
        goto_btn = ttk.Button(sel_bar, text="移動", width=5, command=self.goto_range_input)
        goto_btn.pack(side="left", padx=1)
        ui.tooltip(goto_btn, "選択範囲の先頭へ移動します（Enter）．対象は変わりません．")
        self.add_button = ttk.Button(
            sel_bar,
            text="共有に追加" if self.share else "保存に追加",
            style="Soft.TButton",
            command=self.select_range_input,
        )
        self.add_button.pack(side="left", padx=1)
        ui.tooltip(
            self.add_button, f"選択範囲を{self.target_label}に追加します（Insert / Shift+Enter）．空欄も含まれます．"
        )
        self.remove_button = ttk.Button(
            sel_bar, text="除外", width=5, command=lambda: self.select_range_input(select=False)
        )
        self.remove_button.pack(side="left", padx=1)
        ui.tooltip(
            self.remove_button,
            "選択範囲のセルを共有対象から外します（Delete）．提案セルは「見送り」（今回だけ渡さない）としてAIに伝わります．以後も求めさせない場合は「却下」ボタンを使います．"
            if self.share
            else "選択範囲のセルを保存対象から外します（Delete）．「戻す」で戻せます．",
        )
        remove_blanks_btn = ttk.Button(
            sel_bar, text="空欄を除外", command=lambda: self.select_range_input(select=False, blanks_only=True)
        )
        remove_blanks_btn.pack(side="left", padx=1)
        ui.tooltip(
            remove_blanks_btn,
            "選択範囲内の空欄だけを共有対象から外します．提案セルの空欄は「見送り」（今回だけ渡さない）としてAIに伝わります．数式の空文字列は残ります．"
            if self.share
            else "選択範囲内の空欄だけを保存対象から外します．数式の空文字列は残ります．",
        )
        search_btn = ttk.Button(sel_bar, text="検索", command=self.search_cells)
        search_btn.pack(side="left", padx=1)
        ui.tooltip(search_btn, ui.shortcut_label(self.root, "追加済みのセルや選択範囲を元の値で検索します（{find}）．"))
        # Compact windows hide the permanent cell-detail line; this button keeps
        # the focused cell's detail one click away without costing grid height.
        self.detail_button = ttk.Button(sel_bar, text="詳細", style="Compact.TButton", command=self._show_cell_detail)
        ui.tooltip(self.detail_button, "選択中のセルの詳細と記号の意味を表示します．")

        # One row at every width: both mask-scope choices stay visible as a
        # segmented toggle bound directly to mask_scope.
        mode = self.mode = ttk.Frame(outer)
        mode.pack(fill="x", pady=(0, 5))
        group_label = ttk.Label(mode, text="仮名グループ", style="Strong.TLabel")
        group_label.pack(side="left")
        self.group = ttk.Combobox(mode, width=9, values=(DEFAULT_GROUP, NEW_GROUP))
        self.group.set(DEFAULT_GROUP)
        self.group.pack(side="left", padx=(4, 4))
        self.group.bind("<Return>", lambda _e: self.change_mask())
        self._offer_new_group(self.group)
        group_tip = (
            "新しい名前は，この欄に直接入力します（例：受講者）．Enter で選択範囲を仮名化します．"
            f"同じグループ・型・値のセルには，シートをまたいで同じ仮名を使います．既定は「{DEFAULT_GROUP}」です．"
        )
        ui.tooltip(group_label, group_tip)
        ui.tooltip(self.group, group_tip)
        self.mask_scope_group, self.mask_scope_buttons = ui.segmented_choice(
            mode,
            self.mask_scope,
            (("追加済みだけ", "added"), ("未追加も含む", "whole")),
        )
        self.mask_scope_group.pack(side="left", padx=(0, 4))
        ui.tooltip(self.mask_scope_buttons["added"], lambda: self._mask_tooltip(scope="added"))
        ui.tooltip(self.mask_scope_buttons["whole"], lambda: self._mask_tooltip(scope="whole"))
        self.mask_button = ttk.Button(mode, text="仮名化", style="Compact.Soft.TButton", command=self.change_mask)
        self.mask_button.pack(side="left", padx=1)
        ui.tooltip(self.mask_button, lambda: self._mask_tooltip())
        self.clear_mask_button = ttk.Button(
            mode, text="仮名解除", style="Compact.TButton", command=lambda: self.change_mask(clear=True)
        )
        self.clear_mask_button.pack(side="left", padx=1)
        ui.tooltip(self.clear_mask_button, lambda: self._mask_tooltip(clear=True))
        others = self.others_button = ttk.Menubutton(mode, text="その他", style="Compact.TMenubutton")
        menu = tk.Menu(others, tearoff=False)
        exclude_suffix = "（見送り）" if self.share else ""
        menu.add_command(label="このシート全体を選択範囲にする", command=lambda: self.grid._corner_click())
        menu.add_command(
            label=f"このシートを{self.target_label}から除外{exclude_suffix}", command=self.clear_current_sheet
        )
        menu.add_command(
            label=f"全シートの{self.target_label}を仮名化…", command=lambda: self.change_mask(all_sheets=True)
        )
        menu.add_command(label="全シートの仮名化を解除…", command=lambda: self.change_mask(all_sheets=True, clear=True))
        others.configure(menu=menu)
        others.pack(side="left", padx=1)
        ui.tooltip(others, "シート全体の選択・除外や，全シートへの仮名化・解除を行います．")
        self.redo_button = ttk.Button(
            mode, text="やり直し", style="Compact.TButton", command=self.redo, state="disabled"
        )
        self.redo_button.pack(side="right", padx=1)
        ui.tooltip(self.redo_button, ui.shortcut_label(self.root, "取り消した操作をやり直します（{redo}）．"))
        self.undo_button = ttk.Button(mode, text="戻す", style="Compact.TButton", command=self.undo, state="disabled")
        self.undo_button.pack(side="right", padx=1)
        ui.tooltip(self.undo_button, ui.shortcut_label(self.root, "直前の追加・除外・仮名化を取り消します（{undo}）．"))

        # Main body: sheet list (left) + grid (right)
        body = ttk.PanedWindow(outer, orient="horizontal")
        body.pack(side="top", fill="both", expand=True)

        left = ttk.Frame(body)
        sheet_heading = ttk.Label(left, text="シート", style="Strong.TLabel")
        sheet_heading.pack(anchor="w", pady=(2, 6))
        ui.tooltip(sheet_heading, "★＝提案あり　✓＝追加済みのセル数")
        list_frame = ttk.Frame(left)
        list_frame.pack(fill="both", expand=True)
        self.sheet_list = ui.listbox(list_frame, width=18, scroll="yx")
        self.sheet_list.pack(side="left", fill="both", expand=True)
        self.sheet_list.bind("<<ListboxSelect>>", self.on_sheet_click)
        body.add(left, weight=0)

        right = ttk.Frame(body, padding=(10, 0, 0, 0))
        # Its own row beside the sheet-list heading: a crowded toolbar clips its last widget first.
        self.viewport_label = ttk.Label(right, textvariable=self.viewport_text, style="Hint.TLabel")
        self.viewport_label.pack(side="top", anchor="e", pady=(2, 6))

        detail = self.detail_label = ttk.Label(
            right, textvariable=self.detail_text, style="Status.TLabel", justify="left"
        )
        detail.pack(side="bottom", fill="x", pady=(5, 0))
        ui.wrap_to(detail, right, 12)

        self.grid = GridView(
            right,
            self.store.get,
            self.store.is_loaded,
            self.store.is_selected,
            self.store.group_for,
            self.on_focus_cell,
            self.range_text.set,
            self.on_view,
            on_context_menu=self._show_context_menu,
        )
        self.grid.read_state = self.read_state
        self.range_text.trace_add("write", self._target_changed)
        self.grid.body.bind("<Insert>", lambda _e: self.select_range_input())
        self.grid.body.bind("<Delete>", lambda _e: self.select_range_input(select=False))
        if self.suggestion.spreadsheet_id:
            self.grid.show_message("シート一覧を読み込んでいます…")
        else:
            self.grid.show_message("URL または ID を貼り付けると，ここにシートが表示されます．")
        self.grid.pack(side="top", fill="both", expand=True)
        body.add(right, weight=1)
        self._layout_host = outer
        outer.bind("<Configure>", self._on_layout_configure, add="+")
        self._layout_idle = self.root.after_idle(self._sync_layout_mode)

        # Global shortcuts
        self.id_entry.bind("<Escape>", self.cancel_source)
        self.id_entry.bind("<Return>", lambda _e: self.on_id_submit())
        self.id_entry.bind("<<Paste>>", self._schedule_submit)
        ui.bind_shortcut(root, "undo", self._on_undo_key)
        ui.bind_shortcut(root, "redo", self._on_redo_key)
        # The grid handles Select All before the toplevel sees the key.
        for widget in (self.grid.body, root):
            ui.bind_shortcut(widget, "approve", self._on_approve_shortcut)
        # Override plain Return on each entry before it submits the ID, moves the grid or masks.
        for widget in (self.id_entry, self.range_entry, self.group, root):
            ui.bind_shortcut(widget, "confirm", self._on_confirm_shortcut)
        ui.bind_shortcut(root, "find", self.search_cells)
        root.bind("<F1>", lambda _e: self.show_shortcuts() or "break")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Escape>", lambda _e: self._on_escape())

        if self.suggestion.spreadsheet_id:
            self.id_text.set(self.suggestion.spreadsheet_id)
            if self.share:
                self.id_entry.configure(state="readonly")
                self.source_label.configure(text="対象ID")
                self.source_button.configure(text="対象固定", state="disabled")
                ui.tooltip(
                    self.source_button,
                    "依頼画面では対象を変更できません．別のファイルにする場合は見送って依頼し直してください．",
                )
                self.status.set("シート情報を自動で読み込んでいます…")
            self.submit_timer = self.root.after_idle(self.on_id_submit)
        else:
            self.id_entry.focus_set()

    def _on_layout_configure(self, event) -> None:
        if event.widget is self._layout_host:
            self._sync_layout_mode()

    def _sync_layout_mode(self) -> None:
        self._layout_idle = None
        root = self.root
        if root is None:
            return
        try:
            if not root.winfo_exists() or root.winfo_width() <= 1 or root.winfo_height() <= 1:
                return
            width, height = root.winfo_width(), root.winfo_height()
        except tk.TclError:
            return
        short = height < ui.px(root, 700) or width < ui.px(root, 760)
        if short == self._short:
            return
        self._short = short
        self._apply_compact_layout(short)

    def _sync_compact_id(self) -> None:
        var = self._compact_id_var
        if var is None:
            return
        try:
            sid = (getattr(self.store, "spreadsheet_id", None) or self.id_text.get() or "").strip()
        except Exception:
            sid = ""
        title = (self.book_title or "").strip()
        parts = []
        project = self.project
        if project is not None:
            name = getattr(project, "name", None) or str(project)
            parts.append(f"案件 {review_cells_logic.one_line(name, 12)}")
        if title:
            parts.append(f"「{review_cells_logic.one_line(title, 8)}」")
        if sid:
            parts.append(sid)
        var.set("　".join(parts) or "対象のスプレッドシート")

    def _apply_compact_layout(self, short: bool) -> None:
        def toggle(widget, shown, **pack_kw):
            if widget is None:
                return
            try:
                if not widget.winfo_exists():
                    return
                if shown and not widget.winfo_manager():
                    widget.pack(**pack_kw)
                elif not shown and widget.winfo_manager():
                    widget.pack_forget()
            except tk.TclError:
                pass

        proposal = self.proposal
        steps_kw = {"fill": "x", "pady": (0, 10)}
        if proposal is not None and proposal.winfo_exists() and proposal.winfo_manager():
            steps_kw["before"] = proposal
        toggle(self._steps_bar, not short, **steps_kw)
        wrap = self.description_wrap
        toggle(wrap, not short, fill="x", pady=(5, 0))
        if not short and wrap is not None and wrap.winfo_manager():
            self._fit_description()
        if short and self._proposal_reason:
            self._show_reason_button(True)
        self._sync_reason_panel(short=short)
        grid = self.grid
        grid_kw = {}
        if grid is not None and grid.winfo_exists():
            grid_kw["before"] = grid
        toggle(self.viewport_label, not short, **{**grid_kw, "side": "top", "anchor": "e", "pady": (2, 6)})
        toggle(self.detail_label, not short, **{**grid_kw, "side": "bottom", "fill": "x", "pady": (5, 0)})
        toggle(self.detail_button, short, side="left", padx=1)
        notices = self.notices_frame
        if notices is not None and notices.winfo_exists():
            notices.pack_propagate(not short)
            notices.configure(height=ui.px(notices, 60) if short else 0)
        card = self._layout_card
        compact_id = self._compact_id_label
        title = self._header_title
        if self.share and card is not None and card.winfo_exists():
            if short:
                self._sync_compact_id()
                toggle(compact_id, True, anchor="w", pady=(4, 6), **({"before": card} if card.winfo_manager() else {}))
                toggle(card, False)
                toggle(title, False)
            else:
                toggle(compact_id, False)
                toggle(title, True, anchor="w")
                toggle(card, True, fill="x", pady=(10, 12))

    def _show_reason_button(self, show: bool) -> None:
        button = self.reason_button
        if button is None:
            return
        if show:
            if not button.winfo_manager():
                choices = self.range_choices
                if (
                    choices is not None
                    and choices.winfo_exists()
                    and choices.master is button.master
                    and choices.winfo_manager()
                ):
                    button.pack(side="left", before=choices, padx=(0, 6))
                else:
                    button.pack(side="left", padx=(0, 6))
        elif button.winfo_manager():
            button.pack_forget()

    def _current_mask_scope(self) -> str:
        value = self.mask_scope
        if hasattr(value, "get"):
            value = value.get()
        return "whole" if value == "whole" else "added"

    def _mask_tooltip(self, *, scope: str | None = None, clear: bool = False) -> str:
        effective = scope if scope in ("added", "whole") else self._current_mask_scope()
        areas = self._parse_range_entry(quiet=True) if self.current is not None else []
        counts = review_cells_logic.mask_scope_counts(
            self.store,
            areas,
            scope=effective,
            sheet_bounds=self._sheet_bounds() if effective == "whole" else None,
        )
        return review_cells_logic.mask_scope_tooltip(counts, has_areas=bool(areas), clear=clear)

    def _show_cell_detail(self) -> None:
        text = ""
        var = self.detail_text
        if var is not None and hasattr(var, "get"):
            text = var.get()
        messagebox.showinfo("選択中のセルの詳細", text or DETAIL_HINT, parent=self.root)

    def _entry_has_focus(self) -> bool:
        try:
            focused = self.root.focus_get()
        except KeyError, tk.TclError:
            return False
        return isinstance(focused, (ttk.Entry, tk.Entry, ttk.Combobox))

    def _on_undo_key(self, _event=None):
        if self._entry_has_focus():
            return None
        self.undo()
        return "break"

    def _on_redo_key(self, _event=None):
        if self._entry_has_focus():
            return None
        self.redo()
        return "break"

    def _on_approve_shortcut(self, _event=None):
        if not self._entry_has_focus() and self.active_suggestion().ranges:
            self.approve_suggestion()
            return "break"
        return None

    def _on_confirm_shortcut(self, _event=None):
        if self.store.count:
            self.save()
        return "break"

    def active_suggestion(self) -> Suggestion:
        if self.suggestion.spreadsheet_id in (None, self.store.spreadsheet_id):
            return self._resolved_suggestion or self.suggestion
        return Suggestion()

    def cancel_source(self, _event=None):
        if self.store.spreadsheet_id:
            self.id_text.set(self.store.spreadsheet_id)
            self.on_id_submit()
        return "break"

    def _sync_book_title_label(self) -> None:
        label = self.book_title_label
        if label is None or not label.winfo_exists():
            return
        title = self.book_title or ""
        # A long title must not push the ID entry and its switch button out
        # of narrow windows; the full text stays one click away.
        limit = 12
        truncated = len(title) > limit
        if title:
            label.configure(
                text=f"「{review_cells_logic.one_line(title, limit)}」", cursor="hand2" if truncated else ""
            )
            if not label.winfo_manager():
                label.pack(side="left", before=self.id_entry, padx=(0, 8))
        elif label.winfo_manager():
            label.pack_forget()
        button = self.book_title_button
        if button is not None and button.winfo_exists():
            button.configure(text="全文")
            if truncated:
                if not button.winfo_manager():
                    button.pack(side="left", before=self.id_entry, padx=(0, 8))
            elif button.winfo_manager():
                button.pack_forget()

    def _show_book_title(self, _event=None):
        title = self.book_title or ""
        if not title:
            return
        try:
            sid = (getattr(self.store, "spreadsheet_id", None) or self.id_text.get() or "").strip()
        except Exception:
            sid = ""
        lines = []
        project = self.project
        if project is not None:
            lines.append(f"案件　{getattr(project, 'name', None) or project}")
        lines.append(title)
        if sid:
            lines.append(f"ID　{sid}")
        messagebox.showinfo("スプレッドシートのタイトル", "\n".join(lines), parent=self.root)

    def show_source(self):
        self.source_label.configure(text="対象", style="CardHint.TLabel" if self.share else "Hint.TLabel")
        self._sync_book_title_label()
        self.id_entry.configure(state="readonly", style="Loaded.TEntry")
        self._sync_compact_id()
        if self.share:
            self.source_button.configure(text="対象固定", state="disabled")
        else:
            self.source_button.configure(text="切り替え", command=self.edit_source)

    def edit_source(self):
        if self.book_title_label.winfo_manager():
            self.book_title_label.pack_forget()
        button = self.book_title_button
        if button is not None and button.winfo_exists() and button.winfo_manager():
            button.pack_forget()
        self.id_entry.configure(state="normal", style="TEntry")
        self.source_label.configure(text="URL または ID", style="Strong.TLabel")
        self.source_button.configure(text="開く", command=self.on_id_submit, style="TButton")
        self.id_entry.focus_set()
        self.id_entry.selection_range(0, "end")

    # --- AI proposals panel ----------------------------------------------
    def _build_suggestions(self, parent) -> None:
        self.proposal = ttk.Frame(parent)
        self.proposal.pack(fill="x")
        parent.bind("<Configure>", self._fit_description, add="+")
        self.refresh_suggestions()

    def _fit_description(self, _event=None):
        box = self.description_box
        if box is None or not box.winfo_exists():
            return
        wrap = self.description_wrap
        if self._short:
            if wrap is not None and wrap.winfo_manager():
                wrap.pack_forget()
            if self.reason_button is not None and self._proposal_reason:
                self._show_reason_button(True)
            return
        if box.winfo_width() <= 1:
            return
        if wrap is not None and not wrap.winfo_manager():
            wrap.pack(fill="x", pady=(5, 0))
        # Keep the proposal explanation short; the full reason remains one click away.
        limit = 2
        lines = box.count("1.0", "end", "displaylines")[0]
        height = min(max(1, lines), limit)
        if int(box.cget("height")) != height:
            box.configure(height=height)
        if self.reason_button is not None:
            self._show_reason_button(lines > height)

    def _sync_reason_panel(self, *, short=None) -> None:
        panel = self.reason_panel
        if panel is None or not panel.winfo_exists():
            return
        if short is None:
            short = self._short
        if short or not self._proposal_reason:
            if panel.winfo_manager():
                panel.pack_forget()
            return
        if panel.winfo_manager():
            return
        if self.share:
            steps_bar = self._steps_bar
            if steps_bar is not None and steps_bar.winfo_exists() and steps_bar.winfo_manager():
                panel.pack(fill="x", pady=(0, 6), before=steps_bar)
                return
        else:
            source = self.source
            if source is not None and source.winfo_exists() and source.winfo_manager():
                panel.pack(fill="x", pady=(0, 6), after=source)
                return
        proposal = self.proposal
        if proposal is not None and proposal.winfo_exists() and proposal.winfo_manager():
            panel.pack(fill="x", pady=(0, 6), before=proposal)
        else:
            panel.pack(fill="x", pady=(0, 6))

    def _add_ignore_masks_button(self, row, s: Suggestion) -> None:
        if not (s.groups or s.mask_rules):
            return
        label = "AIの仮名化を使う" if self.ignore_proposed_masks else "AIの仮名化を無視"
        self.ignore_masks_button = ttk.Button(
            row,
            text=label,
            style="Soft.TButton",
            command=self.toggle_ignore_proposed_masks,
        )
        self.ignore_masks_button.pack(side="right", padx=(0, 4))
        ui.tooltip(
            self.ignore_masks_button,
            lambda: (
                "次に提案を追加するときから，AIの仮名化提案を適用します．"
                if self.ignore_proposed_masks
                else "AI提案の仮名化だけを解除し，提案を追加しても仮名化しません．手動設定と選択は残ります．"
            ),
        )

    def refresh_suggestions(self) -> None:
        self.description_box = None
        self.description_wrap = None
        self.reason_button = None
        self.range_choices = None
        self._single_proposal_var = None
        self.ignore_masks_button = None
        for child in self.proposal.winfo_children():
            child.destroy()
        panel = self.reason_panel
        if panel is not None and panel.winfo_exists():
            for child in panel.winfo_children():
                child.destroy()
        s = self.active_suggestion()
        self._proposal_reason = s.reason
        if s.reason and panel is not None and panel.winfo_exists():
            from spsheet_core import review_frame

            box, _text, _toggle = review_frame.reason_block(
                panel,
                s.reason,
                collapsed_lines=2,
                max_lines=6,
            )
            box.pack(fill="x")
        self._sync_reason_panel()
        if self.suggestion.spreadsheet_id not in (None, self.store.spreadsheet_id) and self.store.spreadsheet_id:
            ttk.Label(self.proposal, text="対象を切り替えたため，元の提案は使いません．", style="Hint.TLabel").pack(
                anchor="w", pady=(0, 4)
            )
        # The reason panel already shows the reason on its own.
        details = (s if panel is None else replace(s, reason="")).description()
        if not s.ranges and not details and not s.reason:
            return

        card = ttk.Frame(self.proposal, style="Card.TFrame", padding=(10, 7))
        card.pack(fill="x", pady=(0, 8))

        if s.ranges or s.reason:
            row = ttk.Frame(card, style="CardRow.TFrame")
            row.pack(fill="x")
            ttk.Label(row, text="AIの提案", style="Proposal.TLabel", background=ui.SUBTLE).pack(
                side="left", padx=(0, 8)
            )
            if s.ranges:
                single = len(s.ranges) == 1
                if single:
                    # A single proposal needs no dropdown: show the range and count directly.
                    self._single_proposal_var = tk.StringVar(self.root, value="")
                    single_label = ttk.Label(row, textvariable=self._single_proposal_var, style="Card.TLabel")
                    self.update_proposal_counts()

                    def go(_event=None):
                        self.show_suggested(s.ranges[0])

                    add_prop_btn = ttk.Button(
                        row, text="提案を追加", style="Soft.TButton", command=self.approve_suggestion
                    )
                    add_prop_btn.pack(side="right")
                    ui.tooltip(add_prop_btn, "提案範囲を追加します．AIの仮名化提案が有効なら同時に適用します．")
                    self._add_ignore_masks_button(row, s)
                    go_btn = ttk.Button(row, text="移動", width=5, command=go)
                    go_btn.pack(side="right", padx=(0, 4))
                    ui.tooltip(go_btn, "提案範囲へ移動します．対象は変わりません．")
                    single_label.pack(side="left", fill="x", expand=True, padx=(0, 6))
                else:
                    choices = ttk.Combobox(row, state="readonly", width=10)
                    self.range_choices = choices
                    self.update_proposal_counts()

                    def go(_event=None):
                        if choices.current() >= 0:
                            self.show_suggested(s.ranges[choices.current()])

                    def select_one():
                        if choices.current() >= 0:
                            self.select_suggested_range(s.ranges[choices.current()])

                    add_all_btn = ttk.Button(
                        row, text="全提案を追加", style="Soft.TButton", command=self.approve_suggestion
                    )
                    add_all_btn.pack(side="right")
                    ui.tooltip(
                        add_all_btn,
                        ui.shortcut_label(
                            self.root,
                            "すべての提案範囲を追加します（{approve}）．有効なら仮名化提案も適用します．",
                        ),
                    )
                    self._add_ignore_masks_button(row, s)
                    add_one_btn = ttk.Button(row, text="この範囲を追加", style="Soft.TButton", command=select_one)
                    add_one_btn.pack(side="right", padx=(0, 4))
                    ui.tooltip(add_one_btn, "選んだ提案範囲を追加します．有効なら仮名化提案も適用します．")
                    go_btn = ttk.Button(row, text="移動", width=5, command=go)
                    go_btn.pack(side="right", padx=(0, 4))
                    ui.tooltip(go_btn, "選んだ提案範囲へ移動します．対象は変わりません．")
                    choices.pack(side="left", fill="x", expand=True, padx=(0, 6))
                    choices.bind("<<ComboboxSelected>>", go)
            if s.reason:
                # The full reason must stay reachable with no ranges and in compact layouts,
                # where the independent reason panel is hidden.
                self.reason_button = ttk.Button(
                    row,
                    text="理由の全文",
                    style="Soft.TButton",
                    command=lambda: messagebox.showinfo("提案の理由", s.reason, parent=self.root),
                )
                if self._short:
                    self._show_reason_button(True)

        if details:
            desc_wrap = self.description_wrap = ttk.Frame(card, style="CardRow.TFrame")
            desc_wrap.pack(fill="x", pady=(5, 0))
            box = self.description_box = ui.text_box(
                desc_wrap,
                readonly=True,
                border=False,
                wrap="word",
                scroll="y",
                padx=6,
                pady=3,
                height=1,
            )
            box.insert("1.0", details)
            box.configure(state="disabled")
            box.bind("<Configure>", self._fit_description)
            box.pack(fill="x", expand=True)
            self._fit_description()

    def update_proposal_counts(self):
        ranges = self.active_suggestion().ranges
        if not ranges:
            return
        labels = [
            f"{i}. {area.a1}　{self.target_label} {sum(map(self.store.is_selected, proposal_keys((area,))))}/{area.size} 件"
            for i, area in enumerate(ranges, 1)
        ]
        if len(ranges) == 1:
            single_var = self._single_proposal_var
            if single_var is not None:
                single_var.set(labels[0])
            return
        if self.range_choices is None:
            return
        index = self.range_choices.current()
        self.range_choices.configure(values=labels)
        self.range_choices.current(max(0, index))

    def _sync_proposal_choice(self, area):
        if area not in self.grid.proposals or self.range_choices is None:
            return
        ranges = self.grid.proposals
        index = self.range_choices.current()
        # Identical ranges can be separate feedback targets.
        if 0 <= index < len(ranges) and ranges[index] == area:
            return
        self.range_choices.current(ranges.index(area))

    # --- AI search proposals (separate from ranges and from the selection) ----
    def _build_search_suggestions(self, parent) -> None:
        # Only a slim launcher stays in the main window; the panel itself lives in a
        # separate modeless window so the grid keeps its rows at every window size.
        self.search_proposal = ttk.Frame(parent)
        self.search_proposal.pack(fill="x")
        self._search_editors: dict[int, dict[str, tk.StringVar]] = {}
        self._search_buttons: dict[str, ttk.Button] = {}
        self._search_list = None
        self._search_detail = None
        self._search_results = None
        self._search_results_run = None
        self._search_results_generation = None
        self._search_results_truncated = False
        self._search_status_var = None
        self.refresh_search_suggestions()
        if self._search_views:
            self.open_search_window()

    def _search_book_mismatch(self) -> bool:
        store_id = getattr(self.store, "spreadsheet_id", None)
        return bool(store_id) and self.suggestion.spreadsheet_id not in (None, store_id)

    def _invalidate_search_suggestions(self) -> None:
        """Drop another book's runs and results; delayed replies then discard themselves."""
        self._search_runs.clear()
        self._search_token = None
        self._search_result_selection = {}
        self._search_result_keys = []
        grid = self.grid
        if grid is not None:
            try:
                grid.set_matches(())
            except Exception:
                pass
        if self._search_window is not None:
            self._close_search_window()

    def refresh_search_suggestions(self) -> None:
        if self.search_proposal is None:
            return
        # Search proposals belong to active_suggestion() like ranges do: after
        # switching to another spreadsheet they must not resolve against its
        # identically named tabs, however the panel is reached.
        active = self.active_suggestion()
        mismatched = self._search_book_mismatch()
        self._search_buttons = {}
        if mismatched or not active.search_suggestions:
            self._search_views = ()
            self._search_editors = {}
            self._invalidate_search_suggestions()
            self._refresh_search_launcher(show_notice=bool(mismatched and self.suggestion.search_suggestions))
            return
        self._search_views = normalize_search_suggestions(active.search_suggestions, self.sheets)
        self._search_editors = {
            index: {
                "area": tk.StringVar(self.root, value=view.area.a1),
                "query": tk.StringVar(self.root, value=view.query),
                "mode": tk.StringVar(self.root, value=view.mode),
                "columns": tk.StringVar(self.root, value=",".join(column_label(col) for col in view.result_columns)),
            }
            for index, view in enumerate(self._search_views)
        }
        for editors in self._search_editors.values():
            for editor in editors.values():
                editor.trace_add("write", lambda *_: self._sync_search_panel())
        self._search_result_selection = {}
        if not self._search_views:
            self._invalidate_search_suggestions()
            self._refresh_search_launcher()
            return
        self._search_active = min(self._search_active, len(self._search_views) - 1)
        self._refresh_search_launcher()
        window = self._search_window
        if window is not None and window.winfo_exists():
            self._build_search_window_contents()
        elif not self._screen_closing:
            self.open_search_window()

    def _refresh_search_launcher(self, *, show_notice: bool = False) -> None:
        host = self.search_proposal
        self._search_launch_button = None
        if host is None:
            return
        try:
            if not host.winfo_exists():
                return
        except tk.TclError:
            return
        for child in host.winfo_children():
            child.destroy()
        if not self._search_views:
            if show_notice:
                ttk.Label(host, text="対象を切り替えたため，元の検索提案は使いません．", style="Hint.TLabel").pack(
                    anchor="w"
                )
            return
        ttk.Label(host, text=f"検索提案 {len(self._search_views)} 件", style="Hint.TLabel").pack(side="left")
        self._search_launch_button = ttk.Button(
            host, text="検索提案を開く", style="Soft.TButton", command=self.open_search_window
        )
        self._search_launch_button.pack(side="left", padx=(8, 0))

    def open_search_window(self):
        """Show the search panel in its own window, beside (not instead of) the grid."""
        if not self._search_views or self._screen_closing:
            return None
        window = self._search_window
        if window is not None and window.winfo_exists():
            window.lift()
            window.focus_set()
            return window
        window = tk.Toplevel(self.root)
        window.configure(background=ui.PAPER)
        window.title("検索提案")
        window.transient(self.root)
        task_shell.mark_modeless(window)
        body = ttk.Frame(window, padding=(12, 10))
        body.pack(fill="both", expand=True)
        self._search_window = window
        self._search_window_body = body
        ui.fit_window(window, 780, 540, min_width=580, min_height=360)
        window.protocol("WM_DELETE_WINDOW", self._close_search_window)
        window.bind("<Escape>", lambda _e: self._close_search_window())
        self._build_search_window_contents()
        self._refresh_search_launcher()
        window.lift()
        return window

    def _close_search_window(self) -> None:
        """Hide the panel only: edits, runs and result selections survive a re-open."""
        window = self._search_window
        self._search_window = None
        self._search_window_body = None
        self._search_list = None
        self._search_detail = None
        self._search_results = None
        self._search_results_run = None
        self._search_results_generation = None
        self._search_results_truncated = False
        self._search_status_var = None
        self._search_buttons = {}
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass
        self._refresh_search_launcher()

    def _build_search_window_contents(self) -> None:
        body = self._search_window_body
        if body is None or not body.winfo_exists() or not self._search_views:
            return
        for child in body.winfo_children():
            child.destroy()
        self._search_list = None
        self._search_detail = None
        self._search_results = None
        self._search_results_run = None
        self._search_results_generation = None
        self._search_results_truncated = False
        self._search_buttons = {}
        card = ttk.Frame(body, style="Card.TFrame", padding=(10, 7))
        card.pack(fill="both", expand=True)
        header = ttk.Frame(card, style="CardRow.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="検索提案", style="Proposal.TLabel", background=ui.SUBTLE).pack(side="left", padx=(0, 8))
        count_hint = ttk.Label(header, text=f"{len(self._search_views)} 件", style="CardHint.TLabel")
        count_hint.pack(side="left")
        ui.tooltip(
            count_hint, "対象と条件を確認・修正してから「検索を開始」を押します．一致表示だけでは選択されません．"
        )
        ttk.Button(header, text="閉じる", command=self._close_search_window).pack(side="right")
        # One compact list plus one detail block: twelve proposals stay in this window.
        self._search_list = ui.listbox(
            card,
            height=min(len(self._search_views), 4),
            selectmode="browse",
            scroll="y",
        )
        for view in self._search_views:
            self._search_list.insert("end", view.summary() + (f"（{view.error}）" if view.error else ""))
        self._search_list.pack(fill="x", pady=(4, 0))
        self._search_list.bind("<<ListboxSelect>>", lambda _e: self._search_list_selected())
        self._search_detail = ttk.Frame(card, style="CardRow.TFrame")
        self._search_detail.pack(fill="both", expand=True, pady=(4, 0))
        self._search_list.selection_set(self._search_active)
        self._search_list.see(self._search_active)
        self._rebuild_search_detail()
        self._sync_search_panel()

    def _search_list_selected(self) -> None:
        if self._search_list is None:
            return
        selection = self._search_list.curselection()
        if selection and selection[0] != self._search_active:
            self.select_search_suggestion(selection[0])

    def select_search_suggestion(self, index: int) -> None:
        if not 0 <= index < len(self._search_views):
            return
        self._search_active = index
        listing = self._search_list
        if listing is not None:
            try:
                if listing.winfo_exists():
                    listing.selection_clear(0, "end")
                    listing.selection_set(index)
                    listing.see(index)
            except tk.TclError:
                pass
        self._rebuild_search_detail()
        self._sync_search_panel()

    def _rebuild_search_detail(self) -> None:
        detail = self._search_detail
        if detail is None:
            return
        try:
            if not detail.winfo_exists():
                return
        except tk.TclError:
            return
        for child in detail.winfo_children():
            child.destroy()
        self._search_buttons = {}
        if not self._search_views:
            return
        index = self._search_active
        view = self._search_views[index]
        editors = self._search_editors[index]
        # Two edit rows: on one row the trailing 追加列 entry was clipped at
        # narrow widths (a 640px window must stay fully operable).
        row = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="対象", style="CardHint.TLabel").pack(side="left", padx=(0, 4))
        ttk.Entry(row, textvariable=editors["area"], width=24).pack(side="left")
        ttk.Label(row, text="条件", style="CardHint.TLabel").pack(side="left", padx=(8, 4))
        ttk.Entry(row, textvariable=editors["query"], width=16).pack(side="left")
        row2 = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        row2.pack(fill="x", pady=(3, 0))
        ttk.Label(row2, text="種別", style="CardHint.TLabel").pack(side="left", padx=(0, 4))
        mode_group, _mode_buttons = ui.segmented_choice(
            row2,
            editors["mode"],
            SEARCH_MODES,
            frame_style="CardRow.TFrame",
        )
        mode_group.pack(side="left")
        col_label = ttk.Label(row2, text="追加列", style="CardHint.TLabel")
        col_label.pack(side="left", padx=(8, 4))
        col_entry = ttk.Entry(row2, textvariable=editors["columns"], width=12)
        col_entry.pack(side="left")
        col_tip = "一致行から追加する列を A,F のように指定します．空欄なら一致の表示だけです．"
        ui.tooltip(col_label, col_tip)
        ui.tooltip(col_entry, col_tip)
        # Status and actions get separate rows: sharing one row clipped 検索を開始 at narrow widths.
        self._search_status_var = tk.StringVar(self.root, value=self._search_status_text(index, view))
        status_label = ttk.Label(self._search_detail, textvariable=self._search_status_var, style="CardHint.TLabel")
        status_label.pack(anchor="w", pady=(3, 0))
        ui.wrap_to(status_label, self._search_detail, 12)
        button_row = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        button_row.pack(fill="x", pady=(3, 0))
        buttons = {
            "start": ttk.Button(
                button_row,
                text="検索を開始",
                style="Soft.TButton",
                command=lambda i=index: self.start_search_suggestion(i),
            ),
            "cancel": ttk.Button(button_row, text="検索中止", command=lambda i=index: self.cancel_search_suggestion(i)),
            "goto": ttk.Button(
                button_row, text="移動", width=5, command=lambda i=index: self._goto_selected_search_match(i)
            ),
            "add_selected": ttk.Button(
                button_row,
                text="選んだ行を追加",
                style="Soft.TButton",
                command=lambda i=index: self.add_selected_search_result_columns(i),
            ),
            "add_all": ttk.Button(
                button_row, text="全一致行を追加", command=lambda i=index: self.add_search_result_columns(i)
            ),
        }
        for name in ("start", "cancel", "goto", "add_selected", "add_all"):
            buttons[name].pack(side="left", padx=(0, 4))
        ui.tooltip(buttons["start"], "対象列を読み込んで照合します．一致の表示だけでは選択されません．")
        ui.tooltip(buttons["add_selected"], "一覧で選んだ行の追加列だけを読み込んで選択します．")
        ui.tooltip(buttons["add_all"], "完了した検索の全一致行の追加列を読み込んで選択します．")
        self._search_buttons = buttons
        results_label = ttk.Label(self._search_detail, text="一致した行", style="CardHint.TLabel")
        results_label.pack(anchor="w", pady=(4, 0))
        ui.tooltip(results_label, "行を選ぶと表がそのセルへ移動します．複数選んで追加できます．")
        result_frame = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        result_frame.pack(fill="both", expand=True)
        self._search_results = ui.listbox(result_frame, height=5, selectmode="multiple", scroll="y")
        self._search_results.pack(fill="both", expand=True)
        self._search_results.bind("<<ListboxSelect>>", lambda _e: self._search_results_selected())
        self._search_result_keys: list = []
        self._search_results_run = None
        self._search_results_generation = None
        self._search_results_truncated = False
        self._refresh_search_results()

    def _format_search_result_line(self, key, candidate) -> str:
        return f"{key[0]}!{cell(*key[1:])}　{review_cells_logic.one_line(candidate.display_value, 48)}"

    def _search_overflow_line(self, total: int, shown: int) -> str:
        return f"… ほか {total - shown:,} 件（一覧は先頭 {shown:,} 件まで表示．「全一致行を追加」は全 {total:,} 件が対象です）"

    def _rebuild_search_matches(self) -> None:
        found = set()
        for item in self._search_runs.values():
            found.update(item.matches)
        self.grid.set_matches(found)

    def _refresh_search_results(self, added_keys=None) -> None:
        index = self._search_active
        run = self._search_runs.get(index)
        results = self._search_results
        if run is None:
            self._search_result_keys = []
            self._search_results_run = None
            self._search_results_generation = None
            self._search_results_truncated = False
            if results is not None:
                try:
                    if results.winfo_exists():
                        results.delete(0, "end")
                except tk.TclError:
                    pass
            return

        limit = MAX_DISPLAY_MATCHES
        same_run = self._search_results_run is run and self._search_results_generation == run.generation
        total = len(run.matches)
        if added_keys is not None and same_run:
            new_keys = review_cells_logic.rows_to_append(self._search_result_keys, added_keys, limit)
            if new_keys is not None:
                self._search_result_keys.extend(new_keys)
                shown = len(self._search_result_keys)
                had_overflow, self._search_results_truncated = self._search_results_truncated, total > shown
                if results is not None:
                    try:
                        if results.winfo_exists():
                            if had_overflow:
                                results.delete("end")
                            for key in new_keys:
                                results.insert("end", self._format_search_result_line(key, run.matches[key]))
                            if self._search_results_truncated:
                                results.insert("end", self._search_overflow_line(total, shown))
                    except tk.TclError:
                        pass
                return

        keys = heapq.nsmallest(limit, run.matches) if total > limit else sorted(run.matches)
        self._search_result_keys = keys
        self._search_results_run = run
        self._search_results_generation = run.generation
        self._search_results_truncated = total > len(keys)
        if results is None:
            return
        try:
            if not results.winfo_exists():
                return
        except tk.TclError:
            return
        results.delete(0, "end")
        for key in keys:
            results.insert("end", self._format_search_result_line(key, run.matches[key]))
        if self._search_results_truncated:
            results.insert("end", self._search_overflow_line(total, len(keys)))
        chosen = self._search_result_selection.get(index, set())
        self._search_results_active = False
        try:
            for position, key in enumerate(keys):
                if key in chosen:
                    results.selection_set(position)
        finally:
            self._search_results_active = True

    def _search_results_selected(self) -> None:
        if self._search_results_active is False:
            return
        chosen = {
            self._search_result_keys[i]
            for i in self._search_results.curselection()
            if i < len(self._search_result_keys)
        }
        self._search_result_selection[self._search_active] = chosen
        self._sync_search_panel()
        if chosen:
            self._goto_search_match(sorted(chosen)[0])

    def _goto_search_match(self, key) -> None:
        sheet, row, col = key
        info = self._sheet_by_title(sheet)
        if info is None:
            self.status.set("移動できるシートがありません．")
            return
        if self.current is None or self.current.title != sheet:
            self._open_sheet(info, (row, col))
        else:
            self.grid.move_to(row, col)

    def _goto_selected_search_match(self, index: int) -> None:
        chosen = self._search_result_selection.get(index, set())
        if chosen:
            self._goto_search_match(sorted(chosen)[0])

    def _edited_search_view(self, index: int):
        """Re-validate the panel's current range/conditions; edits never touch the selection."""
        base = self._search_views[index]
        editors = self._search_editors.get(index)
        if editors is None:
            return base
        return review_cells_logic.edited_search_view(
            base,
            editors["area"].get(),
            editors["mode"].get(),
            editors["query"].get(),
            editors["columns"].get(),
            self.sheets,
        )

    def _search_status_text(self, index: int, view=None) -> str:
        view = view if view is not None else self._search_views[index]
        return review_cells_logic.search_status_text(view, self._search_runs.get(index))

    def _sync_search_panel(self) -> None:
        if self._screen_closing or not self._search_views:
            return
        window = self._search_window
        if window is None:
            return
        try:
            if not window.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            index = self._search_active
            view = self._search_views[index]
            run = self._search_runs.get(index)
            effective = self._edited_search_view(index)
            changed = run is not None and effective != view
            if self._search_status_var is not None:
                status = self._search_status_text(index, effective)
                if changed and effective.valid and not run.is_running:
                    status = "検索提案を編集しました．変更後の条件で検索してください．"
                self._search_status_var.set(status)
            if self._search_list is not None:
                for position, item in enumerate(self._search_views):
                    text = item.summary() + (f"（{item.error}）" if item.error else "")
                    if self._search_list.get(position) != text:
                        self._search_list.delete(position)
                        self._search_list.insert(position, text)
                if self._search_list.curselection() != (index,):
                    self._search_list.selection_set(index)
                    self._search_list.see(index)
            busy = self._search_pending() or self._batch_job is not None or self._selection_job is not None
            start_ok = (
                effective.valid
                and self.store.spreadsheet_id is not None
                and self._sheet_by_title(effective.area.sheet) is not None
                and not busy
            )
            chosen = {
                key for key in self._search_result_selection.get(index, set()) if run is not None and key in run.matches
            }
            addable = run is not None and not run.is_running and not changed and bool(view.result_columns)
            states = {
                "start": "normal" if start_ok else "disabled",
                "cancel": "normal" if run is not None and run.is_running else "disabled",
                "goto": "normal" if chosen else "disabled",
                "add_selected": "normal" if addable and chosen else "disabled",
                "add_all": "normal" if addable and run.is_complete and run.matches else "disabled",
            }
            for name, state in states.items():
                button = self._search_buttons.get(name)
                if button is not None:
                    button.configure(state=state)
        except tk.TclError:
            return

    def _active_search_run(self):
        for index, run in (self._search_runs or {}).items():
            if run.is_running:
                return index, run
        return None, None

    def _search_pending(self) -> bool:
        return self._active_search_run()[1] is not None

    def show_suggested(self, requested: CellRange) -> None:
        if self.suggestion.spreadsheet_id not in (None, self.store.spreadsheet_id):
            self.status.set("AIが指定したスプレッドシートを開いてください．")
            return
        if not self.sheets:
            self.status.set("先にスプレッドシートを読み込んでください．")
            return
        sheet = next((s for s in self.sheets if s.title == requested.sheet and s.has_grid), None)
        if sheet is None:
            self.status.set(f"提案されたシート「{requested.sheet}」が，このスプレッドシートにありません．")
            return
        if self.current is None or self.current.title != sheet.title:
            self._open_sheet(sheet, (requested.first_row, requested.first_col), requested)
        else:
            self.grid.highlight = requested
            self._sync_proposal_choice(requested)
            self.grid.move_to(requested.first_row, requested.first_col)
        self.range_text.set(requested.cells_a1)

    def start_search_suggestion(self, index: int) -> None:
        """Start one confirmed search; batches are read through the validated fetch path."""
        if self.suggestion.spreadsheet_id not in (None, self.store.spreadsheet_id):
            # Direct calls after switching books must not search the new book
            # with the old book's proposal (even if a tab name/ID coincides).
            self.status.set("AIが指定したスプレッドシートを開いてください．元のファイル用の検索提案は使えません．")
            return
        if not 0 <= index < len(self._search_views):
            return
        view = self._edited_search_view(index)
        if view.error:
            self.status.set(view.error)
            if index == self._search_active and self._search_status_var is not None:
                self._search_status_var.set(view.error)
            return
        if self._batch_job or self._selection_job or self._search_pending() or self._manual_search_open:
            self.status.set("処理が完了するか，中止してから検索してください．")
            return
        if self.store.spreadsheet_id is None or self._sheet_by_title(view.area.sheet) is None:
            self.status.set("先に対象のスプレッドシートを読み込んでください．")
            return
        try:
            batches = tuple(cell_search.search_batches(view.area))
        except Exception:
            self.status.set("検索する範囲を準備できませんでした．対象を確認して再試行してください．")
            return
        run = SearchRun(batches, query=view.query, mode=view.mode)
        run.start()
        self._search_views = tuple(view if i == index else item for i, item in enumerate(self._search_views))
        self._search_runs[index] = run
        self._search_result_selection[index] = set()
        self._rebuild_search_matches()
        button = self.cancel_load_button
        if button is not None:
            button.configure(text="検索中止")
        self._show_cancel_load(True)
        self._sync_search_panel()
        self._refresh_search_results()
        if run.is_complete:
            self._finish_search(index)
        else:
            self._advance_search()

    def _search_worker(self, spreadsheet_id, batch, expected_gid, epoch, query, mode):
        """Fetch and match off the Tk thread; search batches never enter the selection store."""
        candidates = fetch_candidates(self._client(), spreadsheet_id, batch, expected_gid=expected_gid, epoch=epoch)
        return cell_search.match_candidates(candidates, query, mode)

    def _advance_search(self) -> bool:
        index, run = self._active_search_run()
        if run is None or self.fetching or self._screen_closing:
            return False
        if not self.root.winfo_exists():
            return False
        batch = run.next_batch()
        if batch is None:
            return False
        spreadsheet_id = self.store.spreadsheet_id
        if spreadsheet_id is None:
            run.cancel()
            self._finish_search(index)
            return False
        epoch = self.read_epoch or self.store.epoch or str(self.request_id)
        sheet = self._sheet_by_title(batch.sheet)
        expected_gid = sheet.id if sheet and sheet.id >= 0 else None
        token = object()
        self._search_token = token
        self.fetching = True
        self.loading_box = batch
        self.loading_epoch = epoch
        self._busy(f"検索中… {batch.sheet} {batch.cells_a1}（{run.done_batches + 1}/{run.total_batches} バッチ）")
        generation = run.generation
        query, mode = run.query, run.mode
        self.worker.submit(
            lambda: self._search_worker(spreadsheet_id, batch, expected_gid, epoch, query, mode),
            lambda result, exc: self._search_batch_loaded(
                token, index, run, generation, spreadsheet_id, batch, epoch, result, exc
            ),
        )
        return True

    def _search_batch_loaded(
        self, token, index, expected_run, generation, spreadsheet_id, batch, epoch, matched, exc
    ) -> None:
        if self._search_token is token:
            self._search_token = None
            self.fetching = False
            self.loading_box = None
            self.loading_epoch = None
        run = self._search_runs.get(index)
        current_epoch = self.read_epoch
        if (
            run is not expected_run
            or run.generation != generation
            or not run.is_running
            or self._screen_closing
            or (epoch and current_epoch and epoch != current_epoch)
            or spreadsheet_id != self.store.spreadsheet_id
        ):
            self._fetch_view()  # the fetch slot is free again: resume view or pending search
            self._advance_search()
            return  # stale response from a cancelled or superseded search
        if exc is not None:
            # Fetch and match both ran in the worker; the run stays incomplete, never "no matches".
            run.fail(generation, str(exc) if isinstance(exc, ValueError) else structure.describe_error(exc))
            self._finish_search(index)
            self._fetch_view()
            return
        if not run.accept(generation, batch, matched):
            self._fetch_view()
            self._advance_search()
            return
        added = run.last_added
        for key in added:
            if self.store.is_loaded(*key) and self.store.get(*key) != run.matches[key]:
                self.store.forget_row(*key[:2])  # changed since the row was read: adding it has to read it again
        if added:
            self.grid.add_matches(added)
        if index == self._search_active:
            self._refresh_search_results(added_keys=added)
        self._sync_search_panel()
        if run.is_complete:
            self._finish_search(index)
            return
        # The visible window keeps priority: _fetch_view reads it first and the
        # search resumes from its completion hook when nothing there is unread.
        self._fetch_view()
        self._advance_search()

    def _finish_search(self, index: int) -> None:
        button = self.cancel_load_button
        if button is not None:
            button.configure(text="読み込み中止")
        self._show_cancel_load(False)
        self._refresh_search_results(added_keys=())
        self._sync_search_panel()
        run = self._search_runs.get(index)
        if run is not None and not self._screen_closing:
            self._idle(self._search_status_text(index))

    def cancel_search_suggestion(self, index: int | None = None) -> None:
        if index is None:
            index, run = self._active_search_run()
        else:
            run = self._search_runs.get(index)
        if run is None or not run.cancel():
            return
        self._finish_search(index)

    def add_search_result_columns(self, index: int, keys=None) -> None:
        """Offer matched rows' result columns through the normal load/select path."""
        if self.suggestion.spreadsheet_id not in (None, self.store.spreadsheet_id):
            self.status.set("AIが指定したスプレッドシートを開いてください．元のファイル用の検索提案は使えません．")
            return
        if not 0 <= index < len(self._search_views):
            return
        view = self._search_views[index]
        if self._edited_search_view(index) != view:
            self.status.set("検索提案を編集しました．変更後の条件で検索してください．")
            return
        run = self._search_runs.get(index)
        if run is None or run.is_running or not run.matches:
            self.status.set("一致したセルがまだありません．検索を完了してから追加してください．")
            return
        if keys is None and not run.is_complete:
            self.status.set(
                "検索が完了していないため「全一致行を追加」はできません．再検索するか，一覧で選んだ行を追加してください．"
            )
            return
        chosen = {key: run.matches[key] for key in (run.matches if keys is None else keys) if key in run.matches}
        if not chosen:
            self.status.set("追加する一致行がありません．一覧で一致行を選んでください．")
            return
        found = self._search_result_ranges(index, view, run, chosen)
        if found is None:
            return
        areas, excluded = found

        def after_loading():
            # Reading the rows may bring values that no longer match, and the search may have been edited meanwhile.
            if self._search_runs.get(index) is not run or self._edited_search_view(index) != view:
                self.status.set("検索提案が変わったため，追加しませんでした．変更後の条件で検索してください．")
                return None
            again = self._search_result_ranges(index, view, run, {k: v for k, v in chosen.items() if k in run.matches})
            return again and (again[0], excluded + again[1])

        self._add_ranges(areas, search_excluded=excluded, after_loading=after_loading)

    def _search_result_ranges(self, index, view, run, chosen):
        """(ranges, rows left out) for the rows whose loaded values still match, or None when nothing is left."""
        kept, excluded = review_cells_logic.still_matching_search_keys(
            list(chosen), run.matches, run.query, run.mode, self.store
        )
        if excluded:
            kept_set = set(kept)
            for key in list(chosen):
                if key not in kept_set:
                    run.matches.pop(key, None)
            self._rebuild_search_matches()
            if index == self._search_active:
                self._refresh_search_results()
            self._sync_search_panel()
        if not kept:
            self.status.set(
                f"検索条件に合わなくなった {excluded} 件を除いたため，追加する行がありません．再検索してください．"
            )
            return None
        chosen = {key: run.matches[key] for key in kept if key in run.matches}
        result_keys = view.result_keys(chosen)
        if not result_keys:
            self.status.set("追加する列が指定されていません．一致の表示だけを残します．")
            return None
        return result_ranges(result_keys), excluded

    def add_selected_search_result_columns(self, index: int | None = None) -> None:
        if index is None:
            index = self._search_active
        keys = self._search_result_selection.get(index, set())
        if not keys:
            self.status.set("追加する行を一覧で選んでください．")
            return
        self.add_search_result_columns(index, keys)

    def _active_mask_proposal(self) -> Suggestion | None:
        if self.ignore_proposed_masks:
            return None
        suggestion = self.active_suggestion()
        return suggestion if (suggestion.groups or suggestion.mask_rules) else None

    def _set_ignore_proposed_masks(self, value: bool) -> None:
        self.ignore_proposed_masks = bool(value)
        if self.ignore_masks_button is not None:
            self.ignore_masks_button.configure(
                text="AIの仮名化を使う" if self.ignore_proposed_masks else "AIの仮名化を無視"
            )

    def toggle_ignore_proposed_masks(self) -> None:
        if self._batch_job or self._selection_job:
            self.status.set("処理が完了するか，中止してから切り替えてください．")
            return
        prev_ignore = self.ignore_proposed_masks
        self._set_ignore_proposed_masks(not prev_ignore)
        delta: dict = {}
        if self.ignore_proposed_masks:
            cleared = dict.fromkeys(self.store.proposed_mask_keys())
            if cleared:
                self._begin_undo()
                self.store.apply_groups(cleared)
                delta = self.store.end_change()
                self.refresh_selection()
                self.status.set(
                    f"AIの仮名化提案を無視します（{len(cleared)} 件の仮名化を解除．「戻す」で元に戻せます）"
                )
            else:
                self.status.set("AIの仮名化提案を無視します．提案を追加しても仮名化しません．")
        else:
            self.status.set("AIの仮名化提案を有効に戻しました．提案を追加すると仮名化も適用されます．")
        self._push_delta(self._undo_stack, (delta, prev_ignore))
        self._redo_stack.clear()
        self._sync_undo_buttons()

    def select_suggested_range(self, area: CellRange) -> None:
        self.show_suggested(area)
        if area in self.active_suggestion().ranges and self._sheet_by_title(area.sheet):
            self._add_ranges([area], mask_proposal=self._active_mask_proposal())

    def approve_suggestion(self) -> None:
        """One explicit addition; do not replace choices outside the proposal."""
        suggestion = self.active_suggestion()
        valid = [a for a in suggestion.ranges if self._sheet_by_title(a.sheet)]
        if not valid:
            self.status.set("追加できる提案範囲がありません．対象のシートを確認してください．")
            return
        self._add_ranges(valid, mask_proposal=self._active_mask_proposal())

    def _add_ranges(self, areas, *, mask_proposal=None, search_excluded=0, after_loading=None) -> None:
        def finish():
            nonlocal areas, search_excluded
            if after_loading is not None:
                found = after_loading()
                if found is None:
                    return
                areas, search_excluded = found
            overwrite_masks = True
            # Explicit proposal coordinates are fixed before chunking; value-type
            # eligibility is checked per chunk against the current loaded cells.
            proposed_targets = proposal_group_targets(mask_proposal.groups) if mask_proposal is not None else {}
            if mask_proposal is not None:
                conflicts = review_cells_logic.existing_mask_conflicts(self.store, areas, mask_proposal)
                if conflicts:
                    choice = messagebox.askyesnocancel(
                        "仮名化の上書き確認",
                        f"提案範囲に既に別の仮名化が設定されたセルが {len(conflicts)} 件あります．\n"
                        "AIの仮名化提案で上書きしますか？\n"
                        "（「いいえ」を選ぶと既存の仮名化を残して追加します）",
                        parent=self.root,
                        default="cancel",
                    )
                    if choice is None:
                        return
                    overwrite_masks = bool(choice)
            self._begin_undo()
            chunks = []
            for area in areas:
                chunk_cols = min(area.last_col - area.first_col + 1, 5000)
                chunk_rows = max(1, 5000 // chunk_cols)
                for col0 in range(area.first_col, area.last_col + 1, chunk_cols):
                    col1 = min(area.last_col, col0 + chunk_cols - 1)
                    for row0 in range(area.first_row, area.last_row + 1, chunk_rows):
                        row1 = min(area.last_row, row0 + chunk_rows - 1)
                        chunks.append(CellRange(area.sheet, row0, col0, row1, col1))
            self._selection_job = {
                "chunks": chunks,
                "index": 0,
                "added": 0,
                "masked": 0,
                "processed": 0,
                "total": sum(a.size for a in chunks),
                "selected": 0,
                "label": label,
                "mask": mask_proposal,
                "proposed_targets": proposed_targets,
                "overwrite_masks": overwrite_masks,
                "rules": mask_proposal.mask_rules if mask_proposal else (),
                "rule_index": 0,
                "rule_chunk": 0,
                "timer": None,
                "search_excluded": search_excluded,
            }
            button = self.cancel_load_button
            if button is not None:
                button.configure(text="追加中止")
            self._show_cancel_load(True)
            self._add_next_selection_chunk()

        label = "，".join(a.a1 for a in areas[:2]) + (" ほか" if len(areas) > 2 else "")
        self._load_ranges_then(areas, finish, label=label)

    def _add_next_selection_chunk(self) -> None:
        job = self._selection_job
        if job is None or self._screen_closing:
            return
        # Many small ranges make many chunks: loop, and give the window a turn every 5,000 cells or 500 chunks.
        chunks, cells = job["chunks"], 0
        last = min(len(chunks), job["index"] + 500)
        while job["index"] < last and (not cells or cells + chunks[job["index"]].size <= 5000):
            cells += chunks[job["index"]].size
            self._add_selection_chunk(job, chunks[job["index"]])
        if job["index"] >= len(chunks):
            self._apply_regex_masks(job)
            return
        self.status.set(f"{job['label']} を追加中…（{job['processed']:,}/{job['total']:,} セル）")
        job["timer"] = self.root.after(1, self._add_next_selection_chunk)

    def _add_selection_chunk(self, job, area) -> None:
        self.store.include_loaded_blanks(area)
        keys = set(self.store.selectable_keys_in(area))
        job["added"] += self.store.set_selected(keys, True)
        overwrite = job.get("overwrite_masks", True)
        if job["mask"]:
            proposed = job["proposed_targets"]
            self.store.apply_groups(
                {
                    key: proposed[key]
                    for key in keys
                    if key in proposed and (overwrite or not self.store.is_masked(key))
                },
                proposed=True,
            )
        job["selected"] += len(keys)
        for rule_area, group, mode, query in job["rules"]:
            if mode == "正規表現":
                continue
            matches = {}
            for key in keys:
                if not overwrite and self.store.is_masked(key):
                    continue
                candidate = self.store.get(*key)
                if (
                    rule_area.contains(key)
                    and candidate
                    and candidate.value_type in ("string", "number")
                    and cell_search.value_matches(candidate.value, query, mode)
                ):
                    matches[key] = group
            self.store.apply_groups(matches, proposed=True)
        job["masked"] += sum(self.store.is_masked(key) for key in keys)
        job["index"] += 1
        job["processed"] += area.size

    def _apply_regex_masks(self, job) -> None:
        from .regex_search import match_indices

        if self._selection_job is not job or self._screen_closing:
            return
        while job["rule_index"] < len(job["rules"]):
            area, group, mode, query = job["rules"][job["rule_index"]]
            if mode != "正規表現":
                job["rule_index"] += 1
                job["rule_chunk"] = 0
                continue
            while job["rule_chunk"] < len(job["chunks"]):
                chunk = job["chunks"][job["rule_chunk"]]
                job["rule_chunk"] += 1
                if (
                    chunk.sheet != area.sheet
                    or chunk.last_row < area.first_row
                    or area.last_row < chunk.first_row
                    or chunk.last_col < area.first_col
                    or area.last_col < chunk.first_col
                ):
                    continue
                keys = [
                    key
                    for key in self.store.selectable_keys_in(chunk)
                    if area.contains(key) and self.store.get(*key).value_type in ("string", "number")
                ]
                captured = [self.store.get(*key) for key in keys]
                values = [str(candidate.value) for candidate in captured]
                if not values:
                    continue
                self.status.set(f"{job['label']} の仮名化条件を照合中…")

                def complete(indices, exc, *, current=job, matched_keys=keys, captured_candidates=captured, name=group):
                    if self._selection_job is not current or self._screen_closing:
                        return
                    if exc is not None:
                        self.cancel_batch_load(quiet=True)
                        self.refresh_selection()
                        detail = str(exc) if isinstance(exc, ValueError) else "仮名化条件を照合できませんでした．"
                        self.status.set(f"追加と仮名化を元に戻しました．{detail}")
                        return
                    # A reload may have replaced a cell while the worker ran:
                    # its captured index no longer proves the current value
                    # matches, so stale cells are neither masked nor left
                    # selected under the stale intent.
                    apply_keys, stale_keys = review_cells_logic.regex_mask_revalidation(
                        matched_keys, captured_candidates, indices, self.store
                    )
                    if stale_keys:
                        self.store.set_selected(stale_keys, False)
                        current["added"] = max(0, current["added"] - len(stale_keys))
                    overwrite = current.get("overwrite_masks", True)
                    matches = {key: name for key in apply_keys if overwrite or not self.store.is_masked(key)}
                    current["masked"] += sum(not self.store.is_masked(key) for key in matches)
                    self.store.apply_groups(matches, proposed=True)
                    current["timer"] = self.root.after(1, lambda: self._apply_regex_masks(current))

                try:
                    self.worker.submit(lambda pattern=query, vals=values: match_indices(pattern, vals), complete)
                except Exception:
                    self.cancel_batch_load(quiet=True)
                    self.refresh_selection()
                    self.status.set("条件を照合できなかったため，追加と仮名化を元に戻しました．")
                return
            job["rule_index"] += 1
            job["rule_chunk"] = 0
        self._finish_selection_job(job)

    def _finish_selection_job(self, job) -> None:
        if self._selection_job is not job:
            return
        self._selection_job = None
        self._commit_undo()
        if not self._screen_closing:
            button = self.cancel_load_button
            if button is not None:
                button.configure(text="読み込み中止")
            self._show_cancel_load(False)
            self.refresh_selection()
            excluded_note = (
                f"検索条件に合わなくなった {job['search_excluded']} 件を除きました．"
                if job.get("search_excluded")
                else ""
            )
            self.status.set(
                f"{job['label']}：{self.target_label}に {job['added']} 件追加．範囲内の対象は計 {job['selected']} 件"
                f"（仮名 {job['masked']} 件）．{excluded_note}「戻す」で元に戻せます．"
            )

    def _open_sheet(
        self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None
    ) -> None:
        self.current = sheet
        index = next(i for i, s in enumerate(self.sheets) if s.title == sheet.title)
        if self.sheet_list.curselection() != (index,):
            self.sheet_list.selection_clear(0, "end")
            self.sheet_list.selection_set(index)
            self.sheet_list.see(index)
        self.detail_key = None
        self.detail_text.set(DETAIL_HINT)
        self.grid.proposals = self.active_suggestion().ranges
        if not highlight:
            highlight = next((a for a in self.grid.proposals if a.sheet == sheet.title), None)
        self._sync_proposal_choice(highlight)
        self.grid.set_sheet(sheet, start, highlight)
        self.range_text.set(cell(*self.grid.focus_pos))

    # --- Undo / Redo (delta-based, O(changed) memory & time) -------------
    def _begin_undo(self) -> None:
        if self._selection_job is not None:
            self.cancel_batch_load(quiet=True)
        self._commit_undo()
        self.store.begin_change()

    def _push_delta(self, stack: list, delta) -> None:
        stack.append(delta)
        size = lambda item: len(item[0]) if isinstance(item, tuple) else len(item)
        while len(stack) > MAX_UNDO or (len(stack) > 1 and sum(size(d) for d in stack) > MAX_UNDO_ENTRIES):
            stack.pop(0)

    def _commit_undo(self) -> None:
        delta = self.store.end_change()
        if delta:
            self._push_delta(self._undo_stack, delta)
            self._redo_stack.clear()
            self._sync_undo_buttons()

    def _sync_undo_buttons(self) -> None:
        if hasattr(self, "undo_button"):
            self.undo_button.configure(state="normal" if self._undo_stack else "disabled")
        if hasattr(self, "redo_button"):
            self.redo_button.configure(state="normal" if self._redo_stack else "disabled")

    def _travel_history(self, source, destination, message):
        if self._batch_job or self._selection_job:
            self.cancel_batch_load()
            return
        self._commit_undo()
        if source:
            entry = source.pop()
            if isinstance(entry, tuple):
                delta, prev_ignore = entry
                inverse = self.store.apply_delta(delta) if delta else {}
                cur_ignore = self.ignore_proposed_masks
                self._set_ignore_proposed_masks(prev_ignore)
                self._push_delta(destination, (inverse, cur_ignore))
            else:
                inverse = self.store.apply_delta(entry)
                if inverse:
                    self._push_delta(destination, inverse)
            self._sync_undo_buttons()
            self.refresh_selection()
            self.status.set(message)

    def undo(self) -> None:
        self._travel_history(self._undo_stack, self._redo_stack, "直前の追加・除外または仮名化の変更を元に戻しました．")

    def redo(self) -> None:
        self._travel_history(self._redo_stack, self._undo_stack, "操作をやり直しました")

    # --- loading & batch async fetching ----------------------------------
    def _client(self):
        if self.client is None:
            self.client = self.client_factory()
        return self.client

    def _sheet_by_title(self, title: str) -> SheetInfo | None:
        return next(
            (s for s in self.sheets if getattr(s, "title", None) == title and getattr(s, "has_grid", False)), None
        )

    def _sheet_bounds(self) -> dict[str, tuple[int, int]]:
        return {s.title: (s.rows, s.cols) for s in self.sheets if s.has_grid}

    def _sheet_extent(self, sheet: SheetInfo) -> tuple[int, int]:
        return max(1, sheet.rows or self.grid.n_rows), max(1, sheet.cols or self.grid.n_cols)

    def _next_request(self) -> int:
        self.request_id += 1
        return self.request_id

    def _drop_pending_list(self) -> int:
        """Ignore the answer to an earlier list request, and return the new request's token."""
        self.retry_id = None
        self.set_retry(bool(self.failed_box))
        return self._next_request()

    def _busy(self, message: str) -> None:
        self.status.set(message)
        self.root.configure(cursor="watch")

    def _idle(self, message: str) -> None:
        self.status.set(message)
        self.root.configure(cursor="")

    def _schedule_submit(self, event):
        self.submit_timer = ui.schedule_debounced(self.root, self.submit_timer, 60, self.on_id_submit)

    def on_id_submit(self) -> None:
        if self.submit_timer is not None:
            ui.cancel_after(self.root, self.submit_timer)
            self.submit_timer = None
        text = self.id_text.get()
        spreadsheet_id = extract_spreadsheet_id(text)
        if self.share and self.suggestion.spreadsheet_id and spreadsheet_id != self.suggestion.spreadsheet_id:
            self._idle("依頼された対象IDを変更できません．")
            return
        if spreadsheet_id is None:
            self._idle("IDまたはURLの形式が正しくありません．URLは /spreadsheets/d/ を含むものを指定してください．")
            return
        if spreadsheet_id == self.store.spreadsheet_id and self.sheets:
            self._drop_pending_list()
            self.id_text.set(spreadsheet_id)
            self.show_source()
            self._idle("読み込み済みのスプレッドシートを表示しています．")
            return
        if self.store.count and not messagebox.askokcancel(
            "スプレッドシートの切り替え",
            f"別のスプレッドシートを読み込むと，選択中の {self.store.count} 件が破棄されます．続けますか？",
            parent=self.root,
            default="cancel",
        ):
            self.id_text.set(self.store.spreadsheet_id)
            self.show_source()
            self._idle("切り替えを取り消しました．")
            return
        # Only a confirmed switch stops the work on the current spreadsheet.
        token = self._drop_pending_list()
        self.cancel_batch_load(quiet=True)
        self._prefetch_queue = []
        self.id_text.set(spreadsheet_id)
        self._busy("シート一覧を読み込み中…")
        self.worker.submit(
            lambda: fetch_book_sheets(self._client(), spreadsheet_id),
            lambda result, exc: self._sheets_loaded(token, spreadsheet_id, result, exc),
        )

    def _sheets_loaded(self, token: int, spreadsheet_id: str, loaded, exc) -> None:
        if token != self.request_id:
            return
        if extract_spreadsheet_id(self.id_text.get()) != spreadsheet_id:
            self._idle("入力が変更されたため，読み込みを中止しました．")
            return
        if exc is not None:
            self.load_failure_reason = outcome.reason_for(exc)
            if self.store.spreadsheet_id:
                self.id_text.set(self.store.spreadsheet_id)
                self.show_source()
            self.retry_id = spreadsheet_id
            self.set_retry(True, "一覧を再試行")
            self._idle(structure.describe_error(exc))
            return
        if isinstance(loaded, tuple):
            title, sheets = loaded
        else:
            title, sheets = "", loaded
        self.book_title = title
        if title and self.on_title is not None:
            try:
                self.on_title(title)
            except Exception:
                pass
        self.load_failure_reason = None
        self.read_epoch = str(token)
        self.fetching = False
        self.loading_box = None
        self.loading_epoch = None
        self.store.reset(
            spreadsheet_id,
            [sheet.title for sheet in sheets],
            epoch=self.read_epoch,
            sheet_ids={sheet.title: sheet.id for sheet in sheets if sheet.id >= 0},
        )
        self.ignore_proposed_masks = False
        self._search_runs.clear()
        self._search_token = None
        self.grid.set_matches(())
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._sync_undo_buttons()
        self.show_source()
        self.failed_box = None
        self.set_retry(False)
        self.sheets = sheets
        self._resolved_suggestion = review_cells_logic.resolve_suggestion(self.suggestion, sheets)
        self.refresh_suggestions()
        self.refresh_search_suggestions()
        self.group.set(DEFAULT_GROUP)
        self.range_text.set("")
        self.current = None
        self.saved_keys = frozenset()
        self.detail_key = None
        self.detail_text.set(DETAIL_HINT)
        self.grid.show_message("シートを選ぶと，先頭の範囲が表示されます．")
        self.refresh_sheet_list(force=True)
        self.refresh_selection()
        first = next(
            (i for i, sheet in enumerate(sheets) if sheet.has_grid and not sheet.hidden),
            next((i for i, sheet in enumerate(sheets) if sheet.has_grid), None),
        )
        if first is None:
            self._idle("セルを持つシートがありません．")
            return
        self._idle(f"シート {len(sheets)} 枚を読み込みました．")
        suggested_list = [
            r for r in self.active_suggestion().ranges if any(s.title == r.sheet and s.has_grid for s in sheets)
        ]
        if suggested_list:
            # Queue remaining proposed ranges for quiet background prefetch once view settles.
            self._prefetch_queue = list(suggested_list[1:])
            first_sug = suggested_list[0]
            if self.range_choices is not None:
                self.range_choices.current(self.active_suggestion().ranges.index(first_sug))
            self.show_suggested(first_sug)
            return
        self._prefetch_queue = []
        self.select_sheet(first)

    def on_sheet_click(self, _event=None) -> None:
        selection = self.sheet_list.curselection()
        if selection:
            self.select_sheet(selection[0])

    def select_sheet(self, index: int) -> None:
        sheet = self.sheets[index]
        if not sheet.has_grid:
            self.status.set("このシートは表形式でないか，行数・列数が確認できないため表示できません．")
            self.refresh_sheet_list(force=True)
            return
        if self.current is not None and sheet.title == self.current.title:
            return
        self._open_sheet(sheet)

    # --- range input, sheet / column / row selection ---------------------
    def _target_changed(self, *_args) -> None:
        """The outline is a projection of the entry, never a second operation target."""
        self.grid.set_targets(self.range_text.get(), self._parse_range_entry(quiet=True))

    def _parse_range_entry(self, *, quiet=False) -> list[CellRange]:
        try:
            if self.current is None:
                raise ValueError("先にシートを選んでください")
            return parse_user_ranges(self.range_text.get(), self.current.title, self._sheet_bounds())
        except ValueError as exc:
            if not quiet:
                self.status.set(str(exc))
            return []

    def goto_range_input(self) -> None:
        areas = self._parse_range_entry()
        if not areas:
            return
        first = areas[0]
        if first.sheet != self.current.title:
            self._open_sheet(self._sheet_by_title(first.sheet), (first.first_row, first.first_col))
            # Do not reinterpret unqualified parts against the new tab.
            self.range_text.set(", ".join(a.a1 for a in areas))
        else:
            self.grid.move_to(first.first_row, first.first_col)
        self.grid.body.focus_set()

    def select_range_input(self, *, select: bool = True, blanks_only: bool = False) -> None:
        areas = self._parse_range_entry()
        if not areas:
            return
        self.grid.body.focus_set()
        if select:
            self._add_ranges(areas)
            return
        keys = (
            k
            for area in areas
            for k in self.store.selected_keys_in(area)
            if not blanks_only or self.store.get(*k).value_type == "blank"
        )
        self._exclude(keys, blanks_only)

    def _exclude(self, keys, blanks_only=False):
        self.cancel_batch_load(quiet=True)
        self._begin_undo()
        removed = self.store.set_selected(keys, False)
        self._commit_undo()
        self.refresh_selection()
        target = "選択範囲の空欄を" if blanks_only else ""
        self.status.set(f"{self.target_label}から{target} {removed} 件除外しました．「戻す」で元に戻せます．")

    def clear_current_sheet(self) -> None:
        self.cancel_batch_load(quiet=True)
        if self.current is None:
            return
        sheet_title = self.current.title
        count = self.store.counts_by_sheet().get(sheet_title, 0)
        if not count:
            self.status.set(f"シート「{sheet_title}」に選択中のセルはありません．")
            return
        self._begin_undo()
        self.store.deselect_sheet(sheet_title)
        self._commit_undo()
        self.refresh_selection()
        self.status.set(f"シート「{sheet_title}」の {count} 件を除外しました．「戻す」で戻せます．")

    def _load_ranges_then(
        self, areas: list[CellRange], on_complete, *, label: str, action=None, parent=None, on_abort=lambda: None
    ) -> None:
        """Ensure every block overlapping `areas` is loaded, then invoke `on_complete`; `on_abort` when it is not."""
        self.cancel_batch_load(quiet=True)
        token = self._batch_token
        spreadsheet_id = self.store.spreadsheet_id
        if spreadsheet_id is None:
            return
        missing_tiles = 0
        for area in areas:
            sheet = self._sheet_by_title(area.sheet)
            if sheet is None:
                continue
            missing_tiles += self.store.missing_tile_count(area, *self._sheet_extent(sheet))
        if missing_tiles == 0:
            on_complete()
            return
        est_cells = missing_tiles * TILE_ROWS * TILE_COLS
        if est_cells > LARGE_LOAD_CONFIRM:
            action = action or f"{self.target_label}に追加"
            if not messagebox.askokcancel(
                "広範囲の読み込み確認",
                f"{label} には未読み込みのセルが最大約 {est_cells:,} 件あります．\n"
                f"Google Sheets から読み込み，{action}しますか？（読み込み中でも中止できます）",
                parent=parent or self.root,
                default="cancel",
            ):
                self.status.set("読み込みを取り消しました．")
                on_abort()
                return
            if (
                token != self._batch_token
                or not self.root.winfo_exists()
                or self.store.spreadsheet_id != spreadsheet_id
            ):
                return
        self._batch_job = {
            "spreadsheet_id": spreadsheet_id,
            "areas": list(areas),
            "position": 0,
            "on_complete": on_complete,
            "on_abort": on_abort,
            "label": label,
            "done_blocks": 0,
        }
        self._show_cancel_load(True)
        if not self.fetching:
            self._advance_batch_or_view()

    def _show_cancel_load(self, visible: bool) -> None:
        if self._screen_closing:
            return
        btn = self.cancel_load_button
        if btn is None:
            return
        self.save_button.configure(
            state="normal" if self.store.count and not visible and self._selection_job is None else "disabled"
        )
        if visible:
            if not btn.winfo_manager():
                btn.pack(side="right", before=self.notice_label, padx=(6, 0))
        else:
            if btn.winfo_manager():
                btn.pack_forget()

    def cancel_batch_load(self, *, quiet: bool = False) -> None:
        had_job = self._batch_job is not None or self._selection_job is not None or self._search_pending()
        selection = self._selection_job
        if selection:
            if selection.get("timer"):
                ui.cancel_after(self.root, selection["timer"])
            self._selection_job = None
            delta = self.store.end_change()
            if delta:
                self.store.apply_delta(delta)
            if not self._screen_closing and self.cancel_load_button is not None:
                self.cancel_load_button.configure(text="読み込み中止")
        _search_index, search_run = self._active_search_run()
        if search_run is not None:
            search_run.cancel()
            if not self._screen_closing and self.cancel_load_button is not None:
                self.cancel_load_button.configure(text="読み込み中止")
            self._sync_search_panel()
        job, self._batch_job = self._batch_job, None
        self._batch_token += 1
        self._show_cancel_load(False)
        if job is not None:
            job.get("on_abort", lambda: None)()
        if had_job and not quiet:
            if not self._screen_closing:
                self.refresh_selection()
                self._idle("操作を中止しました．開始前の状態に戻しました．読み込み済みのセルは使えます．")

    def _next_batch_box(self) -> CellRange | None:
        job = self._batch_job
        if not job or job["spreadsheet_id"] != self.store.spreadsheet_id:
            return None
        areas = job["areas"]
        # Continue after the ranges already read, and look at all of them once more at the end.
        for start in dict.fromkeys((job.get("position", 0), 0)):
            for position in range(start, len(areas)):
                sheet = self._sheet_by_title(areas[position].sheet)
                if sheet is None:
                    continue
                box = self.store.plan(areas[position], *self._sheet_extent(sheet))
                if box is not None:
                    job["position"] = position
                    return box
        return None

    def _advance_batch_or_view(self) -> None:
        if self.fetching or not self.grid.winfo_exists():
            return
        if self._batch_job is not None:
            if self._batch_job["spreadsheet_id"] != self.store.spreadsheet_id:
                self.cancel_batch_load(quiet=True)
            else:
                box = self._next_batch_box()
                if box is None:
                    job = self._batch_job
                    self._batch_job = None
                    self._show_cancel_load(False)
                    self._idle(f"{job['label']} の読み込みが完了しました．")
                    job["on_complete"]()
                    self._fetch_view()
                    return
                self._batch_job["done_blocks"] += 1
                self._read_box(
                    self.store.spreadsheet_id,
                    box,
                    progress=f"{self._batch_job['label']} を読み込み中…（{self._batch_job['done_blocks']} ブロック目：{box.sheet}!{box.cells_a1}）",
                )
                return
        self._fetch_view()

    # --- view & background fetch -----------------------------------------
    def on_view(self, window: CellRange) -> None:
        if self.detail_key and not window.contains(self.detail_key):
            self.detail_key = None
            self.detail_text.set(DETAIL_HINT)
        self.viewport_text.set(f"表示 {window.cells_a1}")
        self.view_timer = ui.schedule_debounced(self.root, self.view_timer, self.fetch_delay, self._fetch_view)

    def set_retry(self, visible, label="再試行"):
        if visible:
            self.retry_button.configure(text=label, state="normal")
            self.retry_button.pack(side="right", before=self.notice_label)
        else:
            self.retry_button.pack_forget()

    def retry(self) -> None:
        if self.retry_id:
            if extract_spreadsheet_id(self.id_text.get()) not in (self.retry_id, self.store.spreadsheet_id):
                self.on_id_submit()
                return
            if self.store.spreadsheet_id and not messagebox.askokcancel(
                "一覧を再試行",
                f"次のスプレッドシートの読み込みを再試行しますか？\n{self.retry_id}",
                parent=self.root,
                default="cancel",
            ):
                return
            self.id_text.set(self.retry_id)
            self.on_id_submit()
        elif self.failed_box and not self.fetching:
            self._read_box(self.store.spreadsheet_id, self.failed_box)
        else:
            self.on_id_submit()

    def _fetch_view(self) -> None:
        self.view_timer = None
        if not self.grid.winfo_exists():
            return
        if self._batch_job is not None:
            self._advance_batch_or_view()
            return
        window = self.grid.visible_range()
        spreadsheet_id = self.store.spreadsheet_id
        if self.fetching or window is None or spreadsheet_id is None:
            return
        # Read only the tiles covering what is on screen before any background
        # work. Extending the window upward used to fetch off-screen rows first.
        box = self.store.plan(window, self.grid.n_rows, self.grid.n_cols)
        if box is not None and box != self.failed_box:
            self._read_box(spreadsheet_id, box)
            return
        # The window is loaded (or unreadable): a confirmed search resumes before background prefetch.
        if self._search_pending() and self._advance_search():
            return
        # Current view is loaded: quietly prefetch any remaining AI-suggested ranges.
        while self._prefetch_queue:
            area = self._prefetch_queue[0]
            sheet = self._sheet_by_title(area.sheet)
            if sheet is None:
                self._prefetch_queue.pop(0)
                continue
            pbox = self.store.plan(area, *self._sheet_extent(sheet))
            if pbox is None or pbox == self.failed_box:
                self._prefetch_queue.pop(0)
                continue
            self._read_box(spreadsheet_id, pbox)
            return

    def _read_box(self, spreadsheet_id, box, *, progress: str | None = None) -> None:
        self.fetching = True
        self.loading_box = box
        epoch = self.read_epoch or self.store.epoch or str(self.request_id)
        self.loading_epoch = epoch
        self.refresh_detail()
        self.set_retry(False)
        self._busy(progress or f"{box.sheet} の {box.cells_a1} を読み込み中…")
        sheet = self._sheet_by_title(box.sheet)
        expected_gid = sheet.id if sheet and sheet.id >= 0 else None
        self.worker.submit(
            lambda: fetch_candidates(self._client(), spreadsheet_id, box, expected_gid=expected_gid, epoch=epoch),
            lambda result, exc: self._box_loaded(spreadsheet_id, box, result, exc, epoch=epoch),
        )

    def _box_loaded(self, spreadsheet_id: str, box: CellRange, candidates, exc, *, epoch: str | None = None) -> None:
        current_epoch = self.read_epoch
        if epoch is not None and current_epoch and epoch != current_epoch:
            if self.loading_epoch == epoch:
                self.fetching = False
                self.loading_box = None
                self.loading_epoch = None
                self._fetch_view()
            return
        self.fetching = False
        self.loading_box = None
        self.loading_epoch = None
        if spreadsheet_id != self.store.spreadsheet_id:
            self.cancel_batch_load(quiet=True)
            self._fetch_view()
            return
        if exc is not None:
            self.load_failure_reason = outcome.reason_for(exc)
            self.failed_box = box
            cancelled = self._batch_job is not None
            self.grid.refresh()
            if cancelled:
                self.cancel_batch_load(quiet=True)
            self.set_retry(True)
            self.refresh_detail()
            hint = " 操作を中止しました．再試行後，もう一度操作してください．" if cancelled else ""
            self._idle(f"{box.sheet} {box.cells_a1}：{structure.describe_error(exc)}{hint}")
            window = self.grid.visible_range()
            if window and (
                window.sheet != box.sheet
                or window.first_row > box.last_row
                or window.last_row < box.first_row
                or window.first_col > box.last_col
                or window.last_col < box.first_col
            ):
                self._fetch_view()
            elif self._search_pending():
                self._advance_search()  # a search waiting for this read has its own batches to read
            return
        dropped = self.store.update(box, candidates)
        self.store.mark_loaded(box)
        if (
            self.failed_box
            and self.failed_box.sheet == box.sheet
            and self.store.plan(self.failed_box, self.failed_box.last_row, self.failed_box.last_col) is None
        ):
            self.failed_box = None
            if not self.retry_id:
                self.load_failure_reason = None
        self.set_retry(bool(self.failed_box or self.retry_id))
        if dropped:
            self.refresh_selection()
        else:
            self.refresh_detail()
            self.grid.refresh()
        if self._batch_job is not None:
            self._advance_batch_or_view()
            return
        message = f"{box.sheet} のセルを読み込みました"
        if dropped:
            message += f"．シート側で値が変わったため，{dropped} 件の選択を解除しました"
        if self.failed_box:
            message += f"．未取得の範囲 {self.failed_box.a1} は「再試行」で読み込めます"
        self._idle(message + "．")
        self._fetch_view()

    # --- context menu & shortcuts help -----------------------------------
    def _show_context_menu(self, event, row: int, col: int) -> None:
        if self.current is None:
            return
        col_name = column_label(col)
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label=f"{col_name}{row} を{self.target_label}に追加", command=self.select_range_input)
        exclude_suffix = "（見送り）" if self.share else ""
        menu.add_command(
            label=f"{col_name}{row} を除外{exclude_suffix}", command=lambda: self.select_range_input(select=False)
        )
        menu.add_separator()
        menu.add_command(label=f"{col_name} 列を選択範囲にする", command=lambda: self.range_text.set(col_name))
        menu.add_command(label=f"{row} 行を選択範囲にする", command=lambda: self.range_text.set(str(row)))
        menu.add_command(
            label=ui.shortcut_label(self.root, "このシート全体を選択範囲にする（{select_all}）"),
            command=self.grid._corner_click,
        )
        menu.add_separator()
        if self._current_mask_scope() == "added":
            col_mask_label = f"{col_name} 列の追加済みだけを仮名化"
            row_mask_label = f"{row} 行の追加済みだけを仮名化"
            unmask_label = f"{col_name}{row} の仮名化を解除（追加済みだけ）"
        else:
            col_mask_label = f"{col_name} 列全体（未追加を含む）を仮名化"
            row_mask_label = f"{row} 行全体（未追加を含む）を仮名化"
            unmask_label = f"{col_name}{row} の仮名化を解除（範囲全体）"
        menu.add_command(label=col_mask_label, command=lambda: self._quick_mask(col_name))
        menu.add_command(label=row_mask_label, command=lambda: self._quick_mask(str(row)))
        menu.add_command(label=unmask_label, command=lambda: self._unmask_cell(row, col))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _quick_mask(self, target: str) -> None:
        self.range_text.set(target)
        self.change_mask()

    def _unmask_cell(self, row: int, col: int) -> None:
        """Unmask only the right-clicked cell; the range entry and other cells stay untouched."""
        if self.current is None:
            return
        self.change_mask(clear=True, only_key=(self.current.title, row, col))

    def show_shortcuts(self) -> None:
        dialog = ui.modal_dialog(self.root, title="操作一覧")
        box = ttk.Frame(dialog, padding=18)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="キーボードとマウスの操作", style="Title.TLabel").pack(anchor="w", pady=(0, 10))
        items = (
            ("表の記号", "橙枠＝選択範囲，✓＝追加済み，〈〉＝仮名化済み（未追加は共有されません）"),
            ("クリック / ドラッグ", "橙枠の選択範囲を変更（共有対象は変わりません）"),
            ("Shift + クリック / 矢印", "選択範囲の矩形を伸縮"),
            ("{toggle} + クリック", "セル，行，列を追加．橙枠内のセルは枠から外す"),
            ("{toggle} + ドラッグ", "離れた範囲を橙枠に追加"),
            ("Esc / {find}", "橙枠を解除 / 追加済みのセルを元の値で検索"),
            ("検索提案", "確認して開始．一致表示だけでは共有対象に入らず，追加時に読み込みます"),
            ("Space", "フォーカス中のセルを選択範囲にする"),
            ("列 / 行見出しクリック", "列・行を選択範囲にする（Shiftで複数）"),
            ("列見出し境界ドラッグ", "その列の幅だけを変更（ダブルクリックで戻す）"),
            ("左上「全範囲」／{select_all}", "現在のシート全体を選択範囲にする"),
            ("Insert / Delete", "選択範囲を追加／除外（共有時は提案セルを見送り＝今回だけ渡さないとして通知）"),
            ("仮名化", "既定は「追加済みだけ」．未追加も含める場合は切替ボタンで変更"),
            ("{approve}", "全提案を追加（有効なら仮名化提案も適用）"),
            ("範囲入力 + Enter", "先頭へ移動．Shift+Enter は追加"),
            ("{undo} / {redo}", "選択・仮名化操作を元に戻す／やり直す"),
            ("右クリック", "列・行・シート選択や仮名化のメニューを表示"),
            ("{confirm}", "確認画面へ進む"),
        )
        ttk.Button(box, text="閉じる", command=dialog.destroy).pack(side="bottom", anchor="e", pady=(12, 0))
        for key, desc in items:
            row = ttk.Frame(box)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=ui.shortcut_label(self.root, key), style="Strong.TLabel", width=24).pack(side="left")
            ttk.Label(row, text=desc, style="Hint.TLabel").pack(side="left", fill="x", expand=True)
        dialog.update_idletasks()
        width, height = dialog.winfo_reqwidth(), dialog.winfo_reqheight()
        ui.fit_window(dialog, width, height, min_width=width, min_height=height, measured=True)
        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), focus=dialog, focus_force=True)

    # --- selection & masking ---------------------------------------------
    def _search_snapshot(self, sheet, areas):
        """Copy the candidates for one manual search scope on the Tk thread."""
        return self.store.search_snapshot(sheet=sheet, areas=areas)

    def search_cells(self, _event=None):
        if self._batch_job or self._selection_job or self._search_pending() or not self.current:
            self.status.set("読み込みや処理が完了してから検索してください．")
            return "break"
        self._manual_search_open = True
        origin, target = self.current, self.range_text.get()
        origin_focus = self.grid.focus_pos or (1, 1)
        origin_highlight = self.grid.highlight
        areas = self._parse_range_entry(quiet=True)
        dialog = ui.modal_dialog(self.root, title="セルを検索")
        panel = ttk.Frame(dialog, padding=14)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="一括操作は一致した全セルに適用されます．").pack(anchor="w")
        bar = ttk.Frame(panel)
        bar.pack(fill="x", pady=(8, 4))
        query = tk.StringVar(dialog)
        mode = tk.StringVar(dialog, "部分一致")
        scope = tk.StringVar(dialog, self.target_label + "全体" if self.store.count else "選択範囲")
        entry = ttk.Entry(bar, textvariable=query, width=28)
        entry.pack(side="left", fill="x", expand=True)
        mode_row = ttk.Frame(panel)
        mode_row.pack(fill="x", pady=(0, 3))
        ttk.Label(mode_row, text="照合", style="Hint.TLabel").pack(side="left", padx=(0, 6))
        mode_group, _mode_buttons = ui.segmented_choice(mode_row, mode, SEARCH_MODES)
        mode_group.pack(side="left")
        scope_row = ttk.Frame(panel)
        scope_row.pack(fill="x", pady=(0, 6))
        ttk.Label(scope_row, text="対象", style="Hint.TLabel").pack(side="left", padx=(0, 6))
        scope_group, scope_buttons = ui.segmented_choice(
            scope_row,
            scope,
            (self.target_label + "全体", "開始時のシート", ("選択範囲（未追加含む）", "選択範囲")),
        )
        scope_group.pack(side="left")
        ui.tooltip(scope_buttons["選択範囲"], "橙枠内の未追加セルも読み込んで検索します．")
        result = ttk.Label(panel, text="検索語を入力して Enter", style="Strong.TLabel")
        result.pack(anchor="w")
        original = tk.StringVar(dialog)
        ttk.Entry(panel, textvariable=original, state="readonly").pack(fill="x", pady=6)
        nav = ttk.Frame(panel)
        nav.pack(fill="x", pady=(4, 0))
        actions = ttk.Frame(panel)
        actions.pack(fill="x", pady=(6, 0))
        hits = []
        originals = {}
        index = 0
        search_generation = 0
        results_generation = None
        nav_buttons = []
        bulk_buttons = {}

        def refresh_action_buttons():
            usable = bool(hits) and results_generation == search_generation
            for button in nav_buttons:
                button.configure(state="normal" if usable else "disabled")
            for action, button in bulk_buttons.items():
                if usable:
                    button.configure(text=f"一致した全{len(hits)}件を{action}", state="normal")
                else:
                    button.configure(text=f"一致したセルを{action}", state="disabled")

        def reset(*_):
            nonlocal search_generation, results_generation
            search_generation += 1
            results_generation = None
            hits.clear()
            self.grid.matches.difference_update(originals)
            originals.clear()
            self.grid._schedule()
            result.configure(text="検索語を入力して Enter")
            original.set("")
            refresh_action_buttons()

        def unchanged():
            # Loading a new viewport can drop a cell whose original value changed.
            if not review_cells_logic.search_results_usable(
                hits, originals, self.store, results_generation=results_generation, search_generation=search_generation
            ):
                had_current = results_generation == search_generation and bool(hits)
                reset()
                if had_current:
                    result.configure(text="検索したセルの内容が変わりました．もう一度検索してください．")
                return False
            return True

        def move(step):
            nonlocal index
            if not unchanged():
                return
            index = (index + step) % len(hits)
            sheet, row, col = hits[index]
            if self.current.title != sheet:
                self._open_sheet(self._sheet_by_title(sheet), (row, col))
            self.grid.move_to(row, col)
            result.configure(text=f"{len(hits)} 件中 {index + 1} 件目　{sheet}　{cell(row, col)}")
            original.set(review_cells_logic.stored_text(self.store.get(*hits[index])))

        def find(_event=None):
            nonlocal index, search_generation
            reset()
            if not query.get():
                return
            search_generation += 1
            generation = search_generation
            search_query, search_mode, search_scope = query.get(), mode.get(), scope.get()
            search_areas = tuple(areas) if search_scope == "選択範囲" else None
            search_sheet = origin.title if search_scope == "開始時のシート" else None
            result.configure(text="検索中…")

            def aborted():
                if generation == search_generation and dialog.winfo_exists():
                    result.configure(text="読み込みを中止したため，検索していません．")

            def searched(found, exc):
                nonlocal index, results_generation
                if generation != search_generation or not dialog.winfo_exists():
                    return
                if exc is not None:
                    if isinstance(exc, ValueError):
                        result.configure(text=str(exc))
                    elif isinstance(exc, (re.error, OverflowError, RecursionError)):
                        result.configure(text="正規表現を確認してください．")
                    else:
                        result.configure(text="検索に失敗しました．検索語を確認して再試行してください．")
                    return
                hits.extend(found)
                originals.update(found)
                results_generation = generation
                if not hits:
                    refresh_action_buttons()
                    result.configure(text="一致するセルはありません．")
                    return
                self.grid.matches.update(hits)
                refresh_action_buttons()
                index = 0
                move(0)

            def submit():
                if generation != search_generation or not dialog.winfo_exists():
                    return
                try:
                    # Snapshot on this thread so the worker never scans live store dicts.
                    snapshot = self._search_snapshot(search_sheet, search_areas)
                    self.worker.submit(
                        lambda: cell_search.match_candidates(snapshot, search_query, search_mode),
                        searched,
                    )
                except Exception:
                    result.configure(text="検索を開始できませんでした．")

            if search_areas:
                self._load_ranges_then(
                    search_areas, submit, label=target, action="検索", parent=dialog, on_abort=aborted
                )
            elif search_areas is None:
                submit()
            else:
                result.configure(text="検索する範囲を指定し直してください．")

        def close(_event=None):
            nonlocal search_generation, results_generation
            search_generation += 1
            results_generation = None
            if self._batch_job:
                self.cancel_batch_load()
            self.grid.matches.difference_update(originals)
            self._manual_search_open = False
            if self.current != origin:
                self._open_sheet(origin, origin_focus, origin_highlight)
            else:
                self.grid.highlight = origin_highlight
                self.grid.move_to(*origin_focus)
                self.grid._schedule()
            self.range_text.set(target)
            dialog.destroy()

        def apply(action):
            if results_generation != search_generation or not hits:
                return
            if not unchanged():
                return
            action_hits = tuple(hits)
            try:
                name = group_name(group.get()) if action == "仮名化" else None
            except ValueError as exc:
                result.configure(text=str(exc))
                return
            close()
            if action == "除外":
                self._exclude(action_hits)
            else:
                self._apply_mask(dict.fromkeys(action_hits, name), name is None, ["検索に一致したセル"], False)

        ttk.Button(bar, text="検索", command=find).pack(side="left", padx=(6, 0))
        for label, step in (("前へ", -1), ("次へ", 1)):
            button = ttk.Button(nav, text=label, command=lambda n=step: move(n))
            button.pack(side="left")
            nav_buttons.append(button)
        ttk.Label(actions, text="一括操作", style="Hint.TLabel").pack(side="left", padx=(0, 6))
        for action in ("仮名化", "元の値に戻す", "除外"):
            button = ttk.Button(actions, text="一致したセルを" + action, command=lambda a=action: apply(a))
            button.pack(side="left", padx=2)
            bulk_buttons[action] = button
        if self.share:
            ui.tooltip(
                bulk_buttons["除外"],
                "一致したセルを共有対象から外します．提案セルは「見送り」（今回だけ渡さない）としてAIに伝わります．以後も求めさせない場合は「却下」ボタンを使います．",
            )
        else:
            ui.tooltip(bulk_buttons["除外"], "一致したセルを保存対象から外します．「戻す」で戻せます．")
        ui.tooltip(bulk_buttons["仮名化"], f"一致したセルを仮名化します．{self.target_label}は変わりません．")
        ui.tooltip(
            bulk_buttons["元の値に戻す"], f"一致したセルの仮名化を解除します．{self.target_label}は変わりません．"
        )
        footer = ttk.Frame(panel)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Label(footer, text="仮名グループ").pack(side="left")
        group = ttk.Combobox(footer, values=self.group.cget("values"))
        group.set(self.group.get())
        group.pack(side="left", padx=6)
        self._offer_new_group(group)
        ttk.Button(footer, text="閉じる", command=close).pack(side="right")
        for var in (query, mode, scope):
            var.trace_add("write", reset)
        reset()
        entry.bind("<Return>", find)
        dialog.protocol("WM_DELETE_WINDOW", close)
        ui.activate_modal(dialog, on_escape=close, focus=entry)
        return "break"

    def change_mask(self, *, clear=False, all_sheets=False, only_key=None) -> None:
        if self._batch_job or self._selection_job:
            self.status.set("処理が完了するか，中止してから仮名化してください．")
            return
        try:
            name = None if clear else group_name(self.group.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return
        if only_key is not None:
            sheet, row, col = only_key
            ranges = [CellRange(sheet, row, col, row, col)]
            names = [cell(row, col)]
        elif all_sheets:
            ranges = [None]
            names = ["全シート"]
        else:
            ranges = self._parse_range_entry()
            names = [self.range_text.get()]
        if not ranges:
            return
        if not clear:
            names.append(f"グループ：{name}")
        effective_scope = "whole" if all_sheets else self._current_mask_scope()

        def apply():
            selected_only = effective_scope == "added" and not all_sheets
            if selected_only and not self.store.selected_keys_in_areas(ranges):
                if only_key is not None:
                    self.status.set(f"{names[0]} は追加済みではありません．追加済みだけのまま変更しません．")
                else:
                    self.status.set(
                        "選択範囲に追加済みのセルがないため，仮名化していません．"
                        f"先に{self.target_label}へ追加するか，「未追加も含む」に切り替えてください．"
                    )
                return
            targets = self.store.mask_targets([(area, name) for area in ranges], selected_only=selected_only)
            self._apply_mask(
                targets,
                clear,
                names,
                all_sheets,
                scope=None if all_sheets else effective_scope,
                areas=() if all_sheets else tuple(ranges),
                fully_loaded=not clear,
            )

        if clear or all_sheets or effective_scope == "added":
            # Added-only operations and unmasking never read unselected or unread tiles.
            apply()
        else:
            self._load_ranges_then(ranges, apply, label=names[0], action="仮名化")

    def _apply_mask(self, targets, clear, names, confirm, *, scope=None, areas=(), fully_loaded=False):
        changed = {k: v for k, v in targets.items() if self.store.group_for(k) != v or self.store.is_proposed_mask(k)}
        report = None
        if scope in ("whole", "added") and areas:
            report = review_cells_logic.mask_change_report(
                self.store,
                areas,
                targets,
                changed,
                selected_only=scope == "added",
                fully_loaded=fully_loaded,
                clear=clear,
            )
        if not changed:
            if report is not None:
                self.status.set(review_cells_logic.mask_result_text(report, clear, scope))
            else:
                self.status.set("変更はありません．仮名化できるのは，選択範囲内の文字列と数値です．")
            return
        warnings = self.store.warnings(changed)
        # Only prompt when there are mixed-type warnings or explicit proposed-mask confirmation;
        # regular masking/unmasking applies immediately and is reversible via Ctrl+Z.
        if warnings or confirm:
            action = "元の値に戻します" if clear else "仮名にします"
            text = "\n".join(names + [f"{len(changed)} 件を{action}．{self.target_label}は変わりません．"])
            if not clear:
                text += "\n真偽値と空欄は対象外です．"
                text += "\n同じグループで型と値が同じセルには，シートをまたいで同じ仮名を使います．"
            if warnings:
                text += "\n" + "\n".join(warnings)
            if not messagebox.askokcancel("仮名化の確認", text, parent=self.root, default="cancel"):
                return
        self._begin_undo()
        self.store.apply_groups(changed)
        self._commit_undo()
        if len(set(changed.values())) == 1 and not clear:
            self.group.set(next(iter(changed.values())))
        self.refresh_selection()
        if report is not None:
            self.status.set(review_cells_logic.mask_result_text(report, clear, scope))
        elif clear:
            self.status.set(f"{len(changed)} 件の仮名化を解除しました（「戻す」で元に戻せます）")
        else:
            self.status.set(
                f"{len(changed)} 件を仮名化しました．{self.target_label}は変わりません（「戻す」で戻せます）"
            )

    def read_state(self, key):
        if self.loading_box and self.loading_box.contains(key):
            return "読み込み中"
        if self.failed_box and self.failed_box.contains(key):
            return "取得失敗"
        return "未取得"

    def on_focus_cell(self, sheet: str, row: int, col: int, candidate: Candidate | None) -> None:
        self.detail_key = (sheet, row, col)
        name = f"{review_cells_logic.one_line(sheet, 24)}!{cell(row, col)}"
        if candidate is None and not self.store.is_loaded(sheet, row, col):
            for box, label in ((self.loading_box, "読み込み中"), (self.failed_box, "読み込み失敗．再試行してください")):
                if (
                    box
                    and box.sheet == sheet
                    and box.first_row <= row <= box.last_row
                    and box.first_col <= col <= box.last_col
                ):
                    self.detail_text.set(f"{name} ｜ {label}")
                    return
            self.detail_text.set(f"{name} ｜ 未取得")
        elif candidate is None or (candidate.value_type == "blank" and candidate.source == "blank"):
            state = "追加済み" if self.store.is_selected(self.detail_key) else "範囲の追加に含まれます"
            self.detail_text.set(f"{name} ｜ 空欄（{state}）")
        elif candidate.value_type == "uncalculated":
            self.detail_text.set(f"{name} ｜ 未計算の数式（選択できません）")
        elif candidate.value_type == "error":
            self.detail_text.set(f"{name} ｜ エラー: {candidate.error_type}（選択できません）")
        elif not candidate.selectable:
            self.detail_text.set(f"{name} ｜ 選択できない値")
        else:
            plan = "未追加"
            group = self.store.group_for(self.detail_key)
            if group:
                plan = f"未追加・仮名（{group}）"
            if self.store.is_selected(self.detail_key):
                plan = f"仮名で保存（{group}）" if group else "元の値で保存"
            self.detail_text.set(
                f"{name} ｜ {plan} ｜ {SOURCE_LABELS[candidate.source]}・{TYPE_LABELS[candidate.value_type]}"
                f" ｜ 元の値 {review_cells_logic.one_line(review_cells_logic.stored_text(candidate), 60)}"
            )

    def refresh_detail(self) -> None:
        if self.detail_key:
            self.on_focus_cell(*self.detail_key, self.store.get(*self.detail_key))

    def _update_count_text(self) -> None:
        store = self.store
        if store is None:
            return
        count = store.count
        detail = []
        if count:
            if store.masked_count:
                detail.append(f"仮名化 {store.masked_count}")
            areas = self.active_suggestion().ranges
            if areas:
                outside = count - sum(map(store.is_selected, proposal_keys(areas)))
                if outside:
                    detail.append(f"提案外 {outside}")
        self.count_text.set(f"{self.target_label} {count} 件" + (f"（{'，'.join(detail)}）" if detail else ""))

    def _offer_new_group(self, box) -> None:
        """Picking the last item of a group list clears the field, ready for a new name."""

        def picked(_event):
            if box.get() == NEW_GROUP:
                box.set("")
                self.status.set("新しい仮名グループの名前を入力してください．")

        box.bind("<<ComboboxSelected>>", picked)

    def refresh_selection(self) -> None:
        self.update_proposal_counts()
        self.grid.aliases = self.store.aliases()
        groups = [DEFAULT_GROUP] + [name for _, name in self.active_suggestion().groups]
        groups.extend(sorted({name for _, name in self.store.selected_keys() if name}))
        self.group.configure(values=[*dict.fromkeys(groups), NEW_GROUP])
        self.refresh_detail()
        self._update_count_text()
        self.save_button.configure(
            state="normal" if self.store.count and not self._batch_job and not self._selection_job else "disabled"
        )
        self.refresh_sheet_list()
        self.grid.refresh()

    def refresh_sheet_list(self, force: bool = False) -> None:
        counts = self.store.counts_by_sheet()
        proposed_sheets = {a.sheet for a in self.active_suggestion().ranges}
        badges = tuple((counts.get(sheet.title, 0), sheet.title in proposed_sheets) for sheet in self.sheets)
        if not force and badges == self._badges:
            return
        self._badges = badges
        self.sheet_list.delete(0, "end")
        for index, sheet in enumerate(self.sheets):
            count, has_prop = badges[index]
            label = (
                sheet.title
                + (" ★" if has_prop else "")
                + ("（表なし）" if not sheet.has_grid else "")
                + ("（非表示）" if sheet.hidden else "")
                + (f"   ✓{count}" if count else "")
            )
            self.sheet_list.insert("end", label)
            if not sheet.has_grid:
                self.sheet_list.itemconfig(index, fg=ui.MUTED)
        if self.current is not None:
            for index, sheet in enumerate(self.sheets):
                if sheet.title == self.current.title:
                    self.sheet_list.selection_set(index)
                    self.sheet_list.see(index)

    def clear_all(self) -> None:
        removed = self.store.count
        if not removed:
            return
        undo_hint = ui.shortcut_label(self.root, "「戻す」（{undo}）で元に戻せます．")
        if not messagebox.askokcancel(
            "全件除外の確認",
            f"{self.target_label}から全 {removed} 件を除外しますか？\n除外した後も{undo_hint}",
            parent=self.root,
            default="cancel",
        ):
            return
        self.cancel_batch_load(quiet=True)
        self._begin_undo()
        self.store.clear()
        self._commit_undo()
        self.refresh_selection()
        self.grid.body.focus_set()  # The undo key belongs to an entry while one has the focus.
        self.status.set(f"{self.target_label}から全 {removed} 件を除外しました．{undo_hint}")

    # --- saving ----------------------------------------------------------
    def confirm_values(self, candidates) -> bool | str:
        suggestion = self.active_suggestion()
        expected = {key: name for a, name in suggestion.groups for key in proposal_keys((a,))}
        mismatch = sum(self.store.is_selected(k) and self.store.group_for(k) != group for k, group in expected.items())
        issues = self.store.warnings()
        if not self.ignore_proposed_masks:
            if any(
                not self.store.is_masked(k) and self.store.get(*k).value_type in ("string", "number")
                for area, *_ in suggestion.mask_rules
                for k in self.store.selected_keys_in(area)
            ):
                issues.append("仮名化条件の提案範囲に元の値が残っています．条件と共有内容を確認してください．")
            if mismatch:
                issues.append(f"提案された仮名化と異なるセルが {mismatch} 件あります．真偽値・空欄は仮名化できません．")
        issues.extend(review_cells_logic.proposal_issues(self.store, suggestion.ranges, self._sheet_bounds()))
        proposed = proposal_keys(suggestion.ranges)
        inside = sum(map(self.store.is_selected, proposed))
        comparison = f"提案内 {inside}/{len(proposed)} 件，提案外 {len(candidates) - inside} 件" if proposed else ""
        groups = dict(self.store.selected_keys())
        if issues and not messagebox.askokcancel(
            "共有前の確認" if self.share else "保存前の確認",
            "\n".join(issues) + "\n確認画面に進みますか？",
            parent=self.root,
            default="cancel",
        ):
            return False
        suggested = self.suggestion.save_as
        dest_hint = f"shared/{suggested.name}" if (self.share and suggested) else ""
        dialog = ConfirmDialog(
            self.root,
            candidates,
            sum(bool(g) for g in groups.values()),
            groups=groups,
            share=self.share,
            project_name=self.project.name if self.project else "",
            spreadsheet_id=self.store.spreadsheet_id or "",
            book_title=self.book_title,
            destination_hint=dest_hint,
            comparison=comparison,
            sheet_labels=self._preview_labels,
            mask_sheet_names=bool(self.share and (self.mask_sheet_names or self.sheet_name_choice)),
            sheet_name_choice=bool(self.share and self.sheet_name_choice),
        )
        result = dialog.show()
        self._include_sheet_names = bool(result == "share" and getattr(dialog, "include_sheet_names", False))
        return result

    def choose_destination(self) -> str:
        suggested = self.active_suggestion().save_as
        if self.project:
            output = projects.project(self.project.name).absolute() / "reviewed"
            if suggested and suggested.exists():
                suggested = None
        elif suggested is not None and suggested.parent.is_dir():
            output = suggested.parent.resolve()
        else:
            output = Path.cwd() / "output"
            try:
                output.mkdir(exist_ok=True)
            except OSError:
                output = Path.cwd()
        if suggested and suggested.name:
            name = suggested.name
        else:
            stem = f"reviewed-cells-{projects.timestamp()}"
            name = f"{stem}.json"
            counter = 1
            while self.project and (output / name).exists():
                counter += 1
                name = f"{stem}-{counter}.json"
        return filedialog.asksaveasfilename(
            parent=self.root,
            title="承認済みセルJSONの保存先",
            initialdir=str(output),
            initialfile=name,
            defaultextension=".json",
            confirmoverwrite=False,
            filetypes=[("JSON", "*.json")],
        )

    def save(self) -> None:
        if self._batch_job or self._selection_job or self._search_pending():
            self.status.set("追加が完了するか，読み込みを中止してから確認してください．")
            return
        if extract_spreadsheet_id(self.id_text.get()) != self.store.spreadsheet_id:
            self.status.set("入力したIDが表示中のシートと一致しません．保存するシートのURLかIDを入力してください．")
            return
        if self.store.spreadsheet_id is None or not self.store.count:
            self.status.set(f"{self.target_label}にセルを追加してください．")
            return
        needs_names = self.store.masked_count or (self.share and (self.mask_sheet_names or self.sheet_name_choice))
        if needs_names and self.pseudonyms is None and self.pseudonyms_factory is not None:
            try:
                self.pseudonyms = self.pseudonyms_factory()
            except Exception as exc:
                access.record_error(exc)
                self.status.set(
                    "仮名の設定を読み込めないため，共有も保存もしていません．案件の保存先を確認してください．"
                )
                return
        self.store.pseudonyms = self.pseudonyms
        spreadsheet_id = self.store.spreadsheet_id
        selected_keys = self.store.selected_keys()
        tab_ids = dict(self.store._sheet_ids or {})  # as confirmed: the outcome report matches by these
        candidates = tuple(self.store.selected_candidates())
        confirmed_snapshot = review_cells_logic.selection_snapshot(self.store)
        sheet_labels = None
        mask_names = bool(self.mask_sheet_names)
        name_choice = bool(self.share and self.sheet_name_choice)
        if self.share and (mask_names or name_choice):
            if self.pseudonyms is None:
                self.status.set("シート名や文字を伏せるために必要な仮名設定を読み込めないため，共有を中止しました．")
                return
            self.pseudonyms.remember(
                spreadsheet_id,
                {
                    "sheets": [{"name": s.title, "sheet_id": s.id} for s in self.sheets if s.id >= 0],
                    "named_ranges": [],
                },
            )
            # Persist the lookup now: later GAS shares and structure reads in
            # another process resolve tab names through the saved index.
            if self.project:
                try:
                    cell_exports.save_index(self.project, self.pseudonyms)
                except Exception:
                    self.status.set("仮名の索引を保存できないため，共有を中止しました．")
                    return
            sheet_labels = {s.title: self.pseudonyms.sheet(spreadsheet_id, s.title) for s in self.sheets}
        self._preview_labels = sheet_labels
        masked_info = self.store.masked_metadata()
        payload = approved_payload(
            spreadsheet_id,
            candidates,
            sheet_ids=self.store._sheet_ids or None,
            observed_from=self.store.observed_from,
            observed_to=self.store.observed_to,
            masked_info=masked_info,
            sheet_labels=sheet_labels,
        )
        # The private save keeps the legacy payload; the one-time tab-name choice
        # applies to the shared payload only, so the preview and the share agree.
        private_payload = payload
        if name_choice and not mask_names:
            private_payload = approved_payload(
                spreadsheet_id,
                candidates,
                sheet_ids=self.store._sheet_ids or None,
                observed_from=self.store.observed_from,
                observed_to=self.store.observed_to,
                masked_info=masked_info,
            )
        self._include_sheet_names = False
        action = self.confirm_values(candidates)
        if not action:
            return
        if self.store.spreadsheet_id != spreadsheet_id or extract_spreadsheet_id(self.id_text.get()) != spreadsheet_id:
            self.status.set("確認中に対象が変わりました．保存せず中止しました．")
            return
        if review_cells_logic.selection_snapshot_changed(self.store, confirmed_snapshot):
            self.status.set(
                "確認中に選択またはセルの内容が変わりました．共有・保存せず中止しました．最新の内容で確認し直してください．"
            )
            return
        if self.share:
            if action == "share":
                if self._include_sheet_names and sheet_labels:
                    payload = approved_payload(
                        spreadsheet_id,
                        candidates,
                        sheet_ids=self.store._sheet_ids or None,
                        observed_from=self.store.observed_from,
                        observed_to=self.store.observed_to,
                        masked_info=masked_info,
                    )
                self.confirm_release(payload, selected_keys=selected_keys)
            elif action == "private":
                try:
                    saved = cell_exports.save_private(private_payload)
                except OSError, ValueError:
                    messagebox.showerror(
                        "保存できません", "個人用フォルダの権限と空き容量を確認してください．", parent=self.root
                    )
                    return
                self._record_save(spreadsheet_id, selected_keys, tab_ids)
                feedback = self.review_feedback
                if feedback and not feedback.discard():
                    return  # Saved; the person keeps the window to send the typed message another way.
                messagebox.showinfo("保存のみ", f"AIには共有していません．個人用の保存先\n{saved}", parent=self.root)
                self._committed = True
                self._cancel_timers()
                self.root.destroy()
            return
        while True:
            try:
                destination = self.choose_destination()
                if not destination:
                    self.status.set("保存を中止しました．選択は残っています．")
                    return
                if self.project:
                    root = projects.project(self.project.name).absolute()
                    chosen = Path(destination)
                    destination = projects.json_path(root, "reviewed", chosen.name)
                    if not chosen.parent.samefile(destination.parent):
                        raise ValueError(
                            f"案件「{root.name}」のファイルは次のフォルダに保存してください．\n{destination.parent}"
                        )
                review_cells_logic.write_payload(destination, payload)
                break
            except ValueError as exc:
                message = f"{exc}\n保存先を選び直しますか？"
            except FileExistsError:
                message = "同名のファイルがあります．別の名前で保存しますか？"
            except OSError:
                message = "保存できませんでした．フォルダの場所，空き容量，書き込み権限を確認して，もう一度試しますか？"
            self.status.set("保存できませんでした．選択は残っています．")
            if not messagebox.askokcancel("保存できませんでした", message, parent=self.root, default="cancel"):
                return
        self._record_save(spreadsheet_id, selected_keys, tab_ids)
        saved = Path(destination)
        self.status.set(f"{len(candidates)} 件を保存しました　{saved.name}")
        CommandDialog(
            self.root,
            saved,
            len(payload["cells"]),
            review_cells_logic.follow_up_command(spreadsheet_id, saved, self.project),
        )

    def _record_save(self, spreadsheet_id, selected_keys, tab_ids):
        self.saved_keys = selected_keys
        self.saves.append((spreadsheet_id, frozenset(key for key, _ in selected_keys), tab_ids))

    def choose_denials(self):
        if self._batch_job or self._selection_job or self.store.spreadsheet_id != self.suggestion.spreadsheet_id:
            self.status.set("読み込みや処理が終わってから，却下するセルを指定してください．")
            return
        keys = review_cells_logic.denial_candidates(self.store, self.active_suggestion().ranges, self._sheet_bounds())
        if not keys:
            self.status.set("却下できる提案セルはありません．共有対象から外してから指定してください．")
            return
        dialog = ui.modal_dialog(self.root, title="却下する提案セル")
        ui.fit_window(dialog, 560, 440, min_width=440, min_height=300)
        outer = ttk.Frame(dialog, padding=12)
        outer.pack(fill="both", expand=True)

        def accept():
            chosen = {keys[i] for i in box.curselection()}
            if not self.store.count and chosen:
                if not self.confirm_denials(chosen) or not self.commit_feedback():
                    return
                self.confirmed_denials = chosen
                self._committed = True
                self._cancel_timers()
                self.root.destroy()
                return
            self.pending_denials = chosen
            self.status.set(f"却下候補 {len(chosen)} 件．AIへの共有確定時に再確認します．")
            dialog.destroy()

        ui.button_row(
            outer,
            (
                {"text": "全選択", "command": lambda: box.selection_set(0, "end"), "pack": {"side": "left"}},
                {
                    "text": "全解除",
                    "command": lambda: box.selection_clear(0, "end"),
                    "pack": {"side": "left", "padx": (4, 0)},
                },
                {
                    "text": "指定" if self.store.count else "却下だけ通知…",
                    "style": "Primary.TButton",
                    "command": accept,
                    "pack": {"side": "right"},
                },
                {"text": "キャンセル", "command": dialog.destroy, "pack": {"side": "right", "padx": (0, 6)}},
            ),
            side="bottom",
            fill="x",
            pady=(8, 0),
        )
        ui.divider(outer, side="bottom", pady=(8, 0))
        hint = ttk.Label(
            outer,
            wraplength=ui.px(outer, 520),
            style="Hint.TLabel",
            text=(
                "選んだセルの位置だけを「却下」としてAIに伝えます（値は伝えません）．\n"
                "同じ目的では求め直されません．許可設定は変わりません．\n"
                "選ばなかった未追加セルは「見送り」（今回だけ渡さない）になります．"
            ),
        )
        hint.pack(anchor="w", fill="x", pady=(0, 8))
        ui.wrap_to(hint, outer, 28)
        list_frame = ttk.Frame(outer)
        list_frame.pack(fill="both", expand=True)
        box = ui.listbox(list_frame, selectmode="multiple", height=14, scroll="y")
        box.pack(side="left", fill="both", expand=True)
        pending = self.pending_denials
        for i, key in enumerate(keys):
            box.insert("end", f"{cell(*key[1:])}  {key[0]}")
            if key in pending:
                box.selection_set(i)
        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), focus=box)

    def confirm_denials(self, keys):
        return messagebox.askyesno(
            "却下の通知",
            f"指定した提案セル {len(keys)} 件の却下をAIに通知しますか？\n"
            "位置だけが伝わり，AIは同じ目的でこれらのセルを求め直しません．",
            parent=self.root,
            default="no",
        )

    def confirm_release(self, payload: dict, *, selected_keys=None) -> None:
        cells = payload.get("cells") if isinstance(payload, dict) else None
        if (
            not isinstance(cells, list)
            or not cells
            or any(
                not isinstance(item, dict)
                or item.get("value_type") not in ("string", "number", "boolean", "blank")
                or (
                    item.get("value_type") == "blank"
                    and (
                        item.get("source") != "blank"
                        or item.get("value", False) is not None
                        or item.get("display_value") != ""
                    )
                )
                for item in cells
            )
        ):
            self.status.set("共有できるセルがありません．適格な値を選び直してください．")
            return
        sid = payload["spreadsheet_id"]
        if not self.project or sid != self.suggestion.spreadsheet_id or sid != self.store.spreadsheet_id:
            self.status.set("案件または対象IDが一致しません．共有を中止しました．")
            return
        suggested = self.suggestion.save_as
        name = suggested.name if suggested else None
        if suggested and suggested.exists():
            if not messagebox.askyesno(
                "同名の共有ファイルがあります",
                f"shared/{name} はすでに存在します．自動採番の名前でAIに共有しますか？",
                parent=self.root,
                default="no",
            ):
                return
            name = None
        # ConfirmDialog already presented the exact cells, project, target ID and destination;
        # avoid a redundant modal dialog here. Execution re-checks grants before publishing.
        bounds = self._sheet_bounds()
        selected_coords = {
            key for key, _ in (selected_keys if selected_keys is not None else self.store.selected_keys())
        }
        denied = {
            key
            for key in self.pending_denials
            if key[0] in bounds and 1 <= key[1] <= bounds[key[0]][0] and 1 <= key[2] <= bounds[key[0]][1]
        } - selected_coords
        if denied and not self.confirm_denials(denied):
            return
        if not self.commit_feedback():
            return
        self.confirmed_denials = denied
        self.release = payload, name
        self._committed = True
        self._cancel_timers()
        self.root.destroy()

    def _screen_destroyed(self) -> None:
        self._screen_closing = True
        try:
            self._close_search_window()
        except tk.TclError:
            pass
        self._cancel_timers()

    def _cancel_timers(self) -> None:
        self.cancel_batch_load(quiet=True)
        for name in ("view_timer", "submit_timer", "_layout_idle"):
            timer = getattr(self, name)
            if timer is not None:
                ui.cancel_after(self.root, timer)
                setattr(self, name, None)

    def commit_feedback(self) -> bool:
        feedback = self.review_feedback
        return feedback is None or feedback.commit()

    def _on_escape(self) -> None:
        if not task_shell.modal_child_open(self.root):
            self.on_close()

    def _unsaved_items(self, *, explicit: bool = False) -> tuple[tuple[str, ...], tuple[str, ...]]:
        feedback = self.review_feedback
        feedback_texts = feedback.pending_texts() if feedback is not None else ()
        store = self.store
        saved_keys = self.saved_keys
        selection_changed = bool(store is not None and store.count and store.selected_keys() != saved_keys)
        masked_map = getattr(store, "_masked", {}) if store is not None else {}
        selected_map = getattr(store, "_selected", {}) if store is not None else {}
        unadded_masks = any(key not in selected_map and not mask.proposed for key, mask in masked_map.items())
        suggestion = self.suggestion
        has_mask_proposal = bool(suggestion and (suggestion.groups or suggestion.mask_rules))
        ignore_proposed = bool(self.ignore_proposed_masks and has_mask_proposal)
        denials_changed = bool(self.share and self.pending_denials)
        editor_values = {}
        for index, editors in self._search_editors.items():
            try:
                editor_values[index] = {name: var.get() for name, var in editors.items()}
            except tk.TclError:
                continue
        search_edited = review_cells_logic.search_editors_changed(
            self._search_views,
            editor_values,
            lambda cols: ",".join(column_label(col) for col in cols),
        )
        items = review_cells_logic.cell_review_unsaved_items(
            selection_changed=selection_changed,
            unadded_masks=unadded_masks,
            ignore_proposed_masks=ignore_proposed,
            denials_changed=denials_changed,
            search_edited=search_edited,
            feedback_texts=feedback_texts,
            feedback_sent=explicit,
        )
        return items, feedback_texts

    def on_close(self, *, explicit=False) -> None:
        if self._cancelling:
            return
        self._cancelling = True
        try:
            if not self._committed:
                from spsheet_core import task_shell

                items, feedback_texts = self._unsaved_items(explicit=explicit)
                consequence_parts = []
                if explicit and self.share:
                    if self.load_failure_reason is None:
                        consequence_parts.append("AIには見送りと提案セルの位置が伝わります．許可設定は変わりません．")
                    if self.suggestion.ranges and self.load_failure_reason is None:
                        consequence_parts.append("一部のセルだけを断る場合は，閉じずに「却下」を使います．")
                    if any(bool(text and str(text).strip()) for text in feedback_texts):
                        consequence_parts.append("入力したAIへのメッセージは送信されます．")
                if not task_shell.confirm_discard(
                    self.root,
                    items,
                    title="入力を破棄",
                    consequence="\n".join(consequence_parts),
                ):
                    return
            feedback = self.review_feedback
            if feedback:
                if explicit:
                    if not feedback.commit():
                        return
                else:
                    feedback.clear()
            self.unsaved_at_close = len(self.store.selected_keys() - self.saved_keys)
            self._cancel_timers()
            self.root.destroy()
        finally:
            self._cancelling = False


def main(argv=None, prog=None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser(prog)
    suggestion = suggestion_from_args(parser, parser.parse_args(argv))
    require_person()
    root = ui.new_root()
    # A project keeps one label per typed value across saves; without one, labels are per file.
    factory = (lambda: cell_exports.project_pseudonyms(suggestion.project)) if suggestion.project else None
    app = CellReview(root, suggestion=suggestion, pseudonyms_factory=factory)
    root.mainloop()
    if suggestion != Suggestion():
        print(review_cells_logic.outcome_report(suggestion, app.saves, app.unsaved_at_close))


if __name__ == "__main__":
    main()
