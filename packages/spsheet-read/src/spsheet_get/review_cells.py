"""Human-reviewed selection of values from Google Sheets.

A desktop screen on which a person looks at sheet cells and chooses which
values may be handed to an AI. Supports automatic loading of known targets,
A1 range input (single, rectangular, rows, columns, multi-range), full sheet /
row / column selection with asynchronous batch loading, one-shortcut adoption of
AI proposals, undo/redo, right-click actions, and a searchable final confirmation.
"""

from __future__ import annotations

from collections import Counter
import json
import math
import re
import sys
import threading
import tkinter as tk
from dataclasses import replace
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from spsheet_core import google, outcome, projects, review_style as ui
from spsheet_core.review_style import ThreadWorker
from .cell_args import (MAX_REASON, MAX_SUGGESTIONS, SEARCH_MODES, SearchSuggestion, Suggestion, build_parser,
                        extract_spreadsheet_id, group_name, result_columns as parse_result_columns,
                        suggestion_from_args)
from . import cell_exports, cell_search, structure
from .cell_grid import GridView, MASKED_FG
from .cell_search_panel import SearchRun, normalize_search_suggestions, result_ranges
from .cell_selection import (
    DEFAULT_GROUP, MAX_COLUMN, MAX_FETCH_CELLS, TILE_COLS, TILE_ROWS,
    Candidate, CellRange, SheetInfo, SelectionStore, approved_payload, cell,
    column_label, parse_range, parse_user_ranges, proposal_keys, resolve_range, split_cell,
)
from .grid_read import GridReadSpec, grid_cells, metadata_sheets, sheet_id, validate_grid_response

DETAIL_HINT = "橙枠は選択範囲です．✓は追加済み，〈〉は仮名化済みです．仮名化だけでは追加されません．"

PREFETCH_ROWS = 20  # rows read beyond the window, so scrolling rarely shows an unread cell
LARGE_LOAD_CONFIRM = 12_000  # ask before fetching more than this many unread cells in one bulk action
MAX_UNDO = 50
MAX_UNDO_ENTRIES = 50_000  # cap total stored delta entries across the undo stack
FIELDS = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values("
    "userEnteredValue(stringValue,numberValue,boolValue,formulaValue),"
    "effectiveValue(stringValue,numberValue,boolValue,errorValue(type)),formattedValue))))"
)
SHEET_FIELDS = "properties(title),sheets(properties(sheetId,title,hidden,sheetType,gridProperties(rowCount,columnCount)))"
TYPE_LABELS = {"blank": "空欄", "string": "文字列", "number": "数値", "boolean": "真偽値"}
SOURCE_LABELS = {
    "formula": "数式の計算結果",
    "input": "直接入力",
    "calculated": "計算結果（配列等）",
    "blank": "空欄",
}


def typed_value(value: dict) -> tuple[str, str | float | bool | None]:
    for key, type_name in (
        ("stringValue", "string"),
        ("numberValue", "number"),
        ("boolValue", "boolean"),
    ):
        if key in value:
            item = value[key]
            if ((type_name == "number" and (type(item) not in (int, float) or not math.isfinite(item)))
                    or (type_name == "string" and not isinstance(item, str))
                    or (type_name == "boolean" and type(item) is not bool)):
                return "unsupported", None
            return type_name, item
    return ("unsupported" if value else "blank"), None


def candidates_from_response(response: dict, requested: CellRange, expected_gid: int | None = None) -> list[Candidate]:
    candidates = []
    matched = False
    for sheet in response.get("sheets", []):
        properties = sheet.get("properties", {})
        title = properties.get("title")
        if title != requested.sheet:
            continue
        if expected_gid is not None and sheet_id(properties) != expected_gid:
            continue
        matched = True
        for row, col, data in grid_cells(sheet):
            if not requested.contains((title, row, col)):
                continue
            entered = data.get("userEnteredValue", {})
            effective = data.get("effectiveValue", {})
            error = effective.get("errorValue")
            source = ("formula" if "formulaValue" in entered else "input" if entered
                      else "calculated" if effective else "blank")
            if error is not None:
                value_type, value, error_type = "error", None, error.get("type", "ERROR_TYPE_UNSPECIFIED")
            else:
                value_type, value = typed_value(effective)
                error_type = None
                if value_type == "blank" and source == "input":
                    value_type, value = typed_value(entered)
                elif value_type == "blank" and source == "formula":
                    value_type = "uncalculated"
            display = str(data.get("formattedValue", ""))
            candidates.append(Candidate(title, cell(row, col), source, value_type, value, display, error_type))
    if expected_gid is not None and not matched:
        raise ValueError("取得対象のタブが変わりました．許可範囲とタブを確認してください．")
    return candidates


def fetch_candidates(client, spreadsheet_id: str, requested: CellRange, *, expected_gid, epoch: str) -> list[Candidate]:
    if requested.size > MAX_FETCH_CELLS:
        raise ValueError(f"一度に取得できる上限は{MAX_FETCH_CELLS:,}セルです")
    spec = GridReadSpec(spreadsheet_id, expected_gid, requested.sheet,
                        (requested.first_row - 1, requested.first_col - 1,
                         requested.last_row, requested.last_col),
                        ("userEnteredValue", "effectiveValue", "formattedValue"), epoch)
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id, params={"ranges": requested.a1, "includeGridData": True, "fields": FIELDS},
    )
    return candidates_from_response(validate_grid_response(spec, response), requested, expected_gid)


def _sheets_from_response(response: dict, spreadsheet_id: str) -> list[SheetInfo]:
    sheets = []
    for item in metadata_sheets(response, spreadsheet_id):
        props = item["properties"]
        title = props["title"]
        grid = props.get("gridProperties") or {}
        rows, cols = grid.get("rowCount", 0), grid.get("columnCount", 0)
        if type(rows) is not int or type(cols) is not int or rows < 1 or not 1 <= cols <= MAX_COLUMN:
            rows = cols = 0
        sheets.append(SheetInfo(
            title=title,
            rows=rows,
            cols=cols,
            hidden=bool(props.get("hidden", False)),
            has_grid=props.get("sheetType") == "GRID" and rows > 0,
            id=sheet_id(props),
        ))
    return sheets


def fetch_book_sheets(client, spreadsheet_id: str) -> tuple[str, list[SheetInfo]]:
    """Fetch spreadsheet title and sheet list in one lightweight metadata call."""
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id, params={"fields": "spreadsheetId," + SHEET_FIELDS})
    title = response.get("properties", {}).get("title", "")
    if not isinstance(title, str):
        title = ""
    return title, _sheets_from_response(response, spreadsheet_id)


describe_error = structure.describe_error


def one_line(text: str, limit: int) -> str:
    flat = re.sub(r"[\r\n\t]+", " ", str(text))
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def stored_text(candidate: Candidate) -> str:
    if not candidate.selectable:
        return "—"
    return json.dumps(candidate.value, ensure_ascii=False, allow_nan=False)


def write_payload(destination: str | Path, payload: dict) -> None:
    """Write the approved JSON, refusing to overwrite an existing file."""
    with open(destination, "x", encoding="utf-8", newline="\n") as output:
        json.dump(payload, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")


def quoted(path: str | Path) -> str:
    text = str(path)
    return f'"{text}"' if any(char in text for char in "'‘’‚‛") else f"'{text}'"


def merged_path(saved: Path) -> Path:
    folder = saved.parent
    if folder.name == "reviewed" and folder.parent.parent == Path.cwd() / "projects":
        folder = folder.parent / "data"
    return folder / f"structure-{saved.name}"


def follow_up_command(spreadsheet_id: str, saved: Path, project: Path | None = None) -> str:
    result = merged_path(saved)
    if project:
        return (
            f"uv run --locked --no-sync spsheet-read structure {spreadsheet_id} "
            f"--project {quoted(project.name)} --reviewed-cells {quoted(saved.name)} "
            f"-o {quoted(result.name)}"
        )
    return (
        f'uv run --locked --no-sync spsheet-read structure {spreadsheet_id} '
        f'--reviewed-cells {quoted(saved)} -o {quoted(result)}'
    )


def proposal_issues(store, areas, bounds=None) -> list[str]:
    """Disjoint counts over the union. Only the human sees why an item is absent."""
    if not areas:
        return []
    proposed = proposal_keys(areas)
    missing = Counter()
    shared = 0
    for key in proposed:
        if store.is_selected(key):
            shared += 1
            continue
        candidate = store.get(*key)
        sheet, row, col = key
        if bounds is not None and (sheet not in bounds or row > bounds[sheet][0] or col > bounds[sheet][1]):
            reason = "未取得"
        elif candidate is None:
            reason = "空欄" if store.is_loaded(*key) else "未取得"
        elif candidate.selectable and candidate.value_type != "blank":
            reason = "未選択"
        else:
            reason = {"blank": "空欄", "uncalculated": "未計算", "error": "エラー"}.get(candidate.value_type, "非対応")
        missing[reason] += 1
    issues = []
    outside = store.count - shared
    if outside:
        issues.append(f"AIの提案範囲外のセルが {outside} 件含まれています．")
    if missing:
        counts = "，".join(f"{kind} {missing[kind]} 件"
                          for kind in ("未取得", "空欄", "未計算", "エラー", "非対応", "未選択") if missing[kind])
        issues.append(f"提案内 {shared}/{len(proposed)} 件．対象に含まれない位置：{counts}．")
    return issues


def denial_candidates(store, areas, bounds: dict[str, tuple[int, int]]) -> list[tuple[str, int, int]]:
    """Return unselected proposed keys that exist within known sheet grid bounds."""
    return sorted(
        key for key in proposal_keys(areas)
        if not store.is_selected(key)
        and key[0] in bounds
        and 1 <= key[1] <= bounds[key[0]][0]
        and 1 <= key[2] <= bounds[key[0]][1]
    )


def resolve_suggestion(suggestion: Suggestion, sheets: list[SheetInfo]) -> Suggestion:
    """Resolve sheet_id-based ranges/notes/groups against loaded sheets for human review."""
    if not suggestion.ranges and not suggestion.search_suggestions:
        return suggestion
    resolved_ranges = []
    mapping = {}
    for area in suggestion.ranges:
        resolved = resolve_range(area, sheets) if area.sheet_id is not None else area
        target = resolved if resolved is not None else area
        resolved_ranges.append(target)
        mapping[area] = target
    resolved_notes = tuple((mapping.get(area, resolve_range(area, sheets) or area), note)
                           for area, note in suggestion.notes)
    resolved_groups = tuple((resolve_range(area, sheets) or area if area.sheet_id is not None else area, name)
                            for area, name in suggestion.groups)
    resolved_rules = tuple((resolve_range(area, sheets) or area, group, mode, query)
                           for area, group, mode, query in suggestion.mask_rules)
    # Search areas stay a separate field: they never join ranges, denials or reports.
    resolved_searches = tuple(
        replace(item, area=resolve_range(item.area, sheets) or item.area) for item in suggestion.search_suggestions)
    return replace(suggestion, ranges=tuple(resolved_ranges), notes=resolved_notes, groups=resolved_groups,
                   mask_rules=resolved_rules, search_suggestions=resolved_searches)


class ConfirmDialog(tk.Toplevel):
    """Final check: exact values that will be shared or written, with search/filter and sheet summary."""

    PAGE_SIZE = 200

    def __init__(self, parent, candidates, masked_count: int = 0, *,
                 originals=None, groups=None, share=False, project_name: str = "", comparison="",
                 spreadsheet_id: str = "", book_title: str = "", destination_hint: str = "",
                 mask_sheet_names: bool = False, sheet_labels=None):
        super().__init__(parent)
        self.title("共有する値の最終確認" if share else "保存する値の最終確認")
        self.transient(parent)
        self.result = False
        self.candidates = tuple(candidates)
        self.sheet_labels = sheet_labels or {}
        self.groups = dict(groups or {})
        self.value_label = "共有する値" if share else "保存する値"
        ui.fit_window(self, 960, 720, min_width=640, min_height=480)

        frame = ttk.Frame(self, padding=(18, 12))
        frame.pack(fill="both", expand=True)
        step_labels = ("セルを選択", "共有内容を確認", "完了") if share else ("セルを選択", "保存内容を確認", "結果")
        ui.steps(frame, 2, labels=step_labels)

        # Pack bottom footer first so action buttons remain visible.
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(frame, side="bottom", pady=(8, 0))

        ttk.Button(buttons, text="戻って選び直す", command=self._cancel).pack(side="left")
        if share:
            ttk.Button(buttons, text="この内容をAIに共有", style="Primary.TButton",
                       command=lambda: self._accept("share")).pack(side="right")
            ttk.Button(buttons, text="保存のみ", command=lambda: self._accept("private")).pack(side="right", padx=8)
        else:
            ttk.Button(buttons, text="保存先を選ぶ…", style="Primary.TButton", command=self._accept).pack(side="right")

        # Details panel above footer
        details = ttk.Frame(frame)
        details.pack(side="bottom", fill="x", pady=(8, 0))
        self.details = tk.Text(details, height=3, wrap="char", state="disabled", font="TkDefaultFont",
                               bg=ui.SUBTLE, fg=ui.INK, borderwidth=0, padx=10, pady=6)
        ui.scroll_when_needed(self.details)
        self.details.pack(fill="x")

        # Top header & summary
        heading = f"AIに共有するセル　{len(candidates)} 件" if share else f"保存するセル　{len(candidates)} 件"
        ttk.Label(frame, text=heading + "（絞り込みとページ切替は表示だけを変えます）", style="Subtitle.TLabel").pack(anchor="w")

        counts: dict[str, int] = {}
        for c in candidates:
            label = self.sheet_labels.get(c.sheet, c.sheet)
            counts[label] = counts.get(label, 0) + 1
        sheet_summary = "，".join(f"{one_line(name, 16)}: {n}件" for name, n in list(counts.items())[:3])
        if len(counts) > 3:
            sheet_summary += f" ほか{len(counts) - 3}シート"

        info_lines = [
            f"仮名 {masked_count} 件　／　元の値 {len(candidates) - masked_count} 件"
            + (f"　（{sheet_summary}）" if sheet_summary else "")
        ]
        if comparison:
            info_lines.append(comparison)
        if share:
            target_parts = []
            if project_name:
                target_parts.append(f"案件 {project_name}")
            if book_title:
                target_parts.append(f"ファイル {book_title}")
            if spreadsheet_id:
                target_parts.append(f"ID {spreadsheet_id}")
            if destination_hint:
                target_parts.append(f"保存先 {destination_hint}")
            if target_parts:
                info_lines.append("　｜　".join(target_parts))
            info_lines.append("「保存のみ」は個人用フォルダに保存し，AIには共有しません．")
            if mask_sheet_names:
                info_lines.append("限定開示のため，AIにはシートの仮名とタブID（sheet_id）で渡します．")
        info_lines.append("シート名，タブID，位置，スプレッドシートID，観測期間，値の種類・由来・表示も保存します．")
        summary = ttk.Frame(frame)
        summary.pack(fill="x", pady=(2, 8))
        info = tk.Text(summary, height=min(5, len(info_lines) + 1), wrap="char", font="TkDefaultFont",
                       borderwidth=0, bg=ui.PAPER, fg=ui.MUTED)
        ui.scroll_when_needed(info)
        info.insert("1.0", "\n".join(info_lines))
        info.configure(state="disabled")
        info.pack(fill="x", expand=True)

        # Search & filter bar
        filter_bar = ttk.Frame(frame)
        filter_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(filter_bar, text="絞り込み", style="Hint.TLabel").pack(side="left")
        self.filter_text = tk.StringVar(self)
        ttk.Entry(filter_bar, textvariable=self.filter_text, width=22).pack(side="left", padx=(6, 10))
        self.filter_mode = tk.StringVar(self, value="すべて")
        mode_combo = ttk.Combobox(
            filter_bar, textvariable=self.filter_mode, state="readonly", width=22,
            values=("すべて", "元の値のみ", "仮名化のみ", "元の文字列（重複なし）", "元の数値（重複なし）"),
        )
        mode_combo.pack(side="left")
        self.prev = ttk.Button(filter_bar, text="前", width=3, command=lambda: self._page(-1))
        self.next = ttk.Button(filter_bar, text="次", width=3, command=lambda: self._page(1))
        self.next.pack(side="right")
        self.prev.pack(side="right")
        self.shown_label = ttk.Label(filter_bar, style="Hint.TLabel")
        self.shown_label.pack(side="right")

        # Table
        table_frame = ttk.Frame(frame)
        table_frame.pack(side="top", fill="both", expand=True)
        columns = ("sheet", "cell", "value")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (("sheet", "シート", 150), ("cell", "セル", 72),
                                  ("value", self.value_label + "（実際に渡る内容）", 420)):
            self.table.heading(key, text=label, anchor="w")
            self.table.column(key, width=width, minwidth=56, stretch=key == "value")
        ui.scroll_when_needed(self.table)
        ui.scroll_when_needed(self.table, "x")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.tag_configure("masked", foreground=ui.WARN_FG, background=ui.WARN_BG)

        self.filter_text.trace_add("write", lambda *_: self._populate())
        mode_combo.bind("<<ComboboxSelected>>", lambda _e: self._populate())
        self.table.bind("<<TreeviewSelect>>", self._show_details)
        self._populate()
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())
        self.grab_set()
        self.focus_set()

    def _populate(self) -> None:
        query = self.filter_text.get().strip().casefold()
        mode = self.filter_mode.get()
        if not query and mode == "すべて":
            self.matches = range(len(self.candidates))
        else:
            self.matches = []
            seen = set()
            for index, candidate in enumerate(self.candidates):
                group = self.groups.get(SelectionStore.key(candidate))
                if (mode == "元の値のみ" and group) or (mode == "仮名化のみ" and not group):
                    continue
                kind = {"元の文字列（重複なし）": "string", "元の数値（重複なし）": "number"}.get(mode)
                if kind and (group or candidate.value_type != kind or candidate.value in seen):
                    continue
                if query:
                    label = self.sheet_labels.get(candidate.sheet, candidate.sheet)
                    haystack = f"{label} {candidate.cell} {stored_text(candidate)} {group or ''}".casefold()
                    if query not in haystack:
                        continue
                if kind:
                    seen.add(candidate.value)
                self.matches.append(index)
        self.offset = 0
        self._page(0)

    def _page(self, step):
        self.offset += step * self.PAGE_SIZE
        end = min(len(self.matches), self.offset + self.PAGE_SIZE)
        self.prev.configure(state="normal" if self.offset else "disabled")
        self.next.configure(state="normal" if end < len(self.matches) else "disabled")
        self.table.delete(*self.table.get_children())
        for index in self.matches[self.offset:end]:
            candidate = self.candidates[index]
            group = self.groups.get(SelectionStore.key(candidate))
            val_str = stored_text(candidate)
            self.table.insert(
                "", "end", iid=str(index),
                tags=("masked",) if group else (),
                values=(
                    self.sheet_labels.get(candidate.sheet, candidate.sheet), candidate.cell, one_line(val_str, 300),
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
            note = f"\nAIへの説明　{group}" if group else ""
            self.details.insert("1.0", f"{label}!{saved.cell}\n"
                                f"{self.value_label}　{stored_text(saved)}　表示　{json.dumps(saved.display_value, ensure_ascii=False)}{note}")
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
        self.transient(parent)
        self.geometry(f"{min(720, self.winfo_screenwidth()-40)}x345")
        self.minsize(560, 320)
        frame = ttk.Frame(self, padding=(22, 16))
        frame.pack(fill="both", expand=True)
        ui.steps(frame, 3)
        ttk.Label(frame, text=f"{count} 件のセルを保存しました", style="Title.TLabel").pack(anchor="w", pady=(12, 5))
        message = "手動で保存しました．AIに共有する場合は，AIからの依頼画面で共有するセルを選んでください．"
        ttk.Label(frame, text=message, wraplength=490).pack(anchor="w")
        path = ttk.Entry(frame)
        path.insert(0, str(saved))
        path.configure(state="readonly")
        path.pack(fill="x", pady=(16, 10))
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        ttk.Button(actions, text="保存先をコピー",
                   style="Primary.TButton",
                   command=lambda: self._copy(str(saved))).pack(side="left")
        self.feedback = ttk.Label(actions, style="Status.TLabel", wraplength=260)
        self.feedback.pack(side="left", padx=10)
        ui.divider(frame, pady=(18, 8))
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="閉じる", command=self.destroy).pack(side="right")
        self.more = ttk.Button(frame, text="＋  構造の取得結果と統合する手順",
                               command=self.toggle_commands)
        self.more.pack(anchor="w")
        self.commands = ttk.Frame(frame)
        ttk.Label(self.commands, text="プロジェクトのフォルダで 1 を実行し，成功したら 2 で共有内容を確認します．",
                  wraplength=480, style="Hint.TLabel").pack(anchor="w", pady=(4, 6))
        review = f"uv run --locked --no-sync spsheet-read review-output {quoted(merged_path(saved))} --all"
        for label, line in (("1．統合コマンドをコピー", command), ("2．確認コマンドをコピー", review)):
            row = ttk.Frame(self.commands)
            row.pack(fill="x", pady=3)
            ttk.Button(row, text=label, command=lambda value=line: self._copy(value)).pack(side="left")
            entry = ttk.Entry(row)
            entry.insert(0, line)
            entry.configure(state="readonly")
            entry.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()

    def toggle_commands(self):
        if self.commands.winfo_manager():
            self.commands.pack_forget()
            self.more.configure(text="＋  構造の取得結果と統合する手順")
            self.minsize(560, 320)
        else:
            self.commands.pack(fill="x")
            self.more.configure(text="－  統合の手順を閉じる")
            self.minsize(560, 430)
        self.update_idletasks()
        self.geometry(f"{self.winfo_width()}x{self.winfo_reqheight()+16}")

    def _copy(self, command: str) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(command)
        except tk.TclError:
            self.feedback.configure(text="コピーできませんでした．文字を選択してコピーしてください．")
            return
        self.feedback.configure(text="コピーしました")


class CellReview:
    fetch_delay = 120  # ms to wait after the last scroll before reading the cells now in view
    ignore_proposed_masks = False
    ignore_masks_button: ttk.Button | None = None

    def __init__(self, root: tk.Tk | tk.Toplevel, client_factory=None, worker=None, suggestion: Suggestion | None = None,
                 share: bool = False, on_title=None, *, mask_sheet_names: bool = False, pseudonyms=None,
                 pseudonyms_factory=None):
        self.root = root
        self.suggestion = suggestion or Suggestion()
        self._search_views = normalize_search_suggestions(self.suggestion.search_suggestions)
        self._search_runs: dict[int, SearchRun] = {}
        self._search_token = None
        self._manual_search_open = False
        self._search_active = 0
        self._search_result_selection: dict[int, set] = {}
        self._resolved_suggestion: Suggestion | None = None
        self.ignore_proposed_masks = False
        self.ignore_masks_button: ttk.Button | None = None
        self.on_title = on_title
        self.mask_sheet_names = mask_sheet_names
        self.pseudonyms = pseudonyms
        self.pseudonyms_factory = pseudonyms_factory
        self.book_title = ""
        self.fetching = False
        self.view_timer = None
        self.submit_timer = None
        self.client_factory = client_factory or google.reader
        self.client = None
        self.worker = worker or ThreadWorker(root)
        self.store = SelectionStore()
        self.sheets: list[SheetInfo] = []
        self.current: SheetInfo | None = None
        self.request_id = 0
        self.read_epoch = ""
        self.loading_epoch = None
        self.saved_keys: frozenset = frozenset()
        self.saves: list[tuple[str, frozenset]] = []
        self.share = share
        self.target_label = "共有対象" if share else "保存対象"
        self.release: tuple[dict, str | None] | None = None
        self.unsaved_at_close = 0
        self._badges: tuple = ()
        self._undo_stack: list = []
        self._redo_stack: list = []
        self._batch_job: dict | None = None
        self._selection_job: dict | None = None
        self._batch_token = 0
        self._screen_closing = False
        self._prefetch_queue: list[CellRange] = []

        self.id_text = tk.StringVar(root)
        self.range_text = tk.StringVar(root)
        self.viewport_text = tk.StringVar(root, value="表示範囲 —")
        self.status = tk.StringVar(root, value="共有するセルは自分で選びます．確定するまでAIに共有されません．")
        self.count_text = tk.StringVar(root, value="共有対象 0 件" if share else "保存対象 0 件")
        self.detail_key = None
        self.failed_box = None
        self.loading_box = None
        self.retry_id = None
        self.load_failure_reason = None
        self.detail_text = tk.StringVar(root, value="")
        self._build()

    # --- layout ----------------------------------------------------------
    def _build(self) -> None:
        root = self.root
        self.project = self.suggestion.project
        root.title("スプレッドシートのセル確認" + (f"  |  {self.project.name}" if self.project else ""))
        ui.configure(root)
        ui.fit_window(root, 1280, 820, min_width=730, min_height=550)
        outer = ttk.Frame(root, padding=(16, 10))
        outer.pack(fill="both", expand=True)
        outer.bind("<Destroy>", lambda event: self._screen_destroyed() if event.widget is outer else None)
        # Sharing is a confirmation screen: the common header, options and decisions frame the cell picker.
        layout = None
        strong = "Strong.TLabel"
        if self.share:
            from spsheet_core import review_frame
            layout = review_frame.build(outer, "AIに共有するセルを確認",
                                        [(f"案件　{self.project.name}", "CardStrong.TLabel")] if self.project else ())
            outer, strong = layout.body, "CardStrong.TLabel"

        step_labels = ("セルを選択", "共有内容を確認", "完了") if self.share else ("セルを選択", "保存内容を確認", "結果")
        ui.steps(outer, 1, labels=step_labels)

        # Source bar
        self.source = ttk.Frame(layout.card, style="CardRow.TFrame") if layout else ttk.Frame(outer)
        self.source.pack(fill="x", pady=(2, 0) if layout else (0, 8))
        if self.project and not layout:
            ttk.Label(self.source, text=f"案件　{self.project.name}", style="Strong.TLabel",
                      wraplength=220).pack(side="left", padx=(0, 12))
        self.source_label = ttk.Label(self.source, text="URL または ID", style=strong)
        self.source_label.pack(side="left", padx=(0, 8))
        self.book_title_label = ttk.Label(self.source, text="", style=strong)
        self.id_entry = ttk.Entry(self.source, textvariable=self.id_text)
        self.id_entry.pack(side="left", fill="x", expand=True)
        self.source_button = ttk.Button(self.source, text="開く", style="Primary.TButton", command=self.on_id_submit)
        self.source_button.pack(side="right", padx=(8, 0))

        # Pack footer and notices first so a short window can never squeeze them out.
        if layout:
            footer = layout.footer
            self.save_button = review_frame.decisions(
                layout, on_decline=lambda: self.on_close(explicit=True),
                on_reject=self.choose_denials if self.suggestion.ranges else None,
                on_execute=self.save, execute_label="共有する")["execute"]
            self.save_button.configure(state="disabled")
        else:
            footer = ttk.Frame(outer)
            footer.pack(side="bottom", fill="x", pady=(6, 0))
            ui.divider(outer, side="bottom", pady=(5, 0))
            self.save_button = ttk.Button(footer, text="保存内容を確認 (Ctrl+Enter)", style="Primary.TButton",
                                          command=self.save, state="disabled")
            self.save_button.pack(side="right")
        choices = ttk.Frame(outer)
        choices.pack(side="bottom", fill="x")
        ttk.Button(choices, text="検索 (Ctrl+F)", command=self.search_cells).pack(side="left", padx=(0, 6))
        ttk.Button(choices, text="空欄を除外",
                   command=lambda: self.select_range_input(select=False, blanks_only=True)).pack(side="right")
        ttk.Label(choices, text="空欄も追加されます．空欄の除外は橙枠内だけに適用します．",
                  style="Hint.TLabel").pack(side="left")
        ttk.Button(footer, text="全件除外", command=self.clear_all).pack(side="right", padx=(0, 6))
        ttk.Button(footer, text="操作一覧 (F1)",
                   command=self.show_shortcuts).pack(side="right", padx=(0, 6))
        if layout:
            from spsheet_core.feedback import Feedback
            self.review_feedback = Feedback(layout.options,
                                            [f"提案 {i}" for i in range(1, len(self.suggestion.ranges) + 1)])
        ttk.Label(footer, textvariable=self.count_text, style="Strong.TLabel").pack(side="left", padx=(10, 0) if layout else 0)

        notices = ttk.Frame(outer)
        notices.pack(side="bottom", fill="x")
        self.cancel_load_button = ttk.Button(notices, text="読み込み中止", style="Danger.TButton",
                                             command=self.cancel_batch_load)
        self.retry_button = ttk.Button(notices, text="再試行", command=self.retry, state="disabled")
        self.notice_label = status = ttk.Label(notices, textvariable=self.status, style="Status.TLabel", wraplength=500)
        status.pack(side="left", fill="x", expand=True)
        ui.wrap_to(status, notices, 140)

        # AI proposal panel
        self._build_suggestions(outer)
        self._build_search_suggestions(outer)

        # One A1 target for every operation. Navigation never commits a change.
        sel_bar = ttk.Frame(outer)
        sel_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(sel_bar, text="選択範囲 (A1)", style="Strong.TLabel").pack(side="left")
        self.range_entry = ttk.Entry(sel_bar, textvariable=self.range_text, width=10)
        self.range_entry.pack(side="left", fill="x", expand=True, padx=(6, 4))
        self.range_entry.bind("<Return>", lambda _e: self.goto_range_input())
        self.range_entry.bind("<Shift-Return>", lambda _e: self.select_range_input())
        self.range_entry.bind("<FocusIn>", lambda _e: self.range_entry.selection_range(0, "end"))
        ttk.Button(sel_bar, text="移動", width=5, command=self.goto_range_input).pack(side="left", padx=2)
        self.add_button = ttk.Button(sel_bar, text=f"{self.target_label}に追加", style="Soft.TButton",
                                     command=self.select_range_input)
        self.add_button.pack(side="left", padx=2)
        self.remove_button = ttk.Button(sel_bar, text="除外", width=5,
                                        command=lambda: self.select_range_input(select=False))
        self.remove_button.pack(side="left", padx=2)

        mode = ttk.Frame(outer)
        mode.pack(fill="x", pady=(0, 5))
        ttk.Label(mode, text="仮名グループ", style="Strong.TLabel").pack(side="left")
        self.group = ttk.Combobox(mode, width=9, values=(DEFAULT_GROUP,))
        self.group.set(DEFAULT_GROUP)
        self.group.pack(side="left", padx=6)
        self.mask_button = ttk.Button(mode, text="仮名化", width=7, style="Soft.TButton", command=self.change_mask)
        self.mask_button.pack(side="left", padx=2)
        ttk.Button(mode, text="仮名解除", width=8, command=lambda: self.change_mask(clear=True)).pack(side="left", padx=2)
        others = ttk.Menubutton(mode, text="その他")
        menu = tk.Menu(others, tearoff=False)
        menu.add_command(label="このシート全体を選択範囲にする", command=lambda: self.grid._corner_click())
        menu.add_command(label=f"このシートを{self.target_label}から除外", command=self.clear_current_sheet)
        menu.add_command(label=f"全シートの{self.target_label}を仮名化…", command=lambda: self.change_mask(all_sheets=True))
        menu.add_command(label="全シートの仮名化を解除…", command=lambda: self.change_mask(all_sheets=True, clear=True))
        others.configure(menu=menu)
        others.pack(side="left", padx=2)
        self.redo_button = ttk.Button(mode, text="やり直し", width=8, command=self.redo, state="disabled")
        self.redo_button.pack(side="right", padx=2)
        self.undo_button = ttk.Button(mode, text="戻す", width=5, command=self.undo, state="disabled")
        self.undo_button.pack(side="right", padx=2)

        # Main body: sheet list (left) + grid (right)
        body = ttk.PanedWindow(outer, orient="horizontal")
        body.pack(side="top", fill="both", expand=True)

        left = ttk.Frame(body)
        ttk.Label(left, text="シート（★=提案あり）", style="Strong.TLabel").pack(anchor="w", pady=(2, 6))
        list_frame = ttk.Frame(left)
        list_frame.pack(fill="both", expand=True)
        self.sheet_list = tk.Listbox(list_frame, width=18, exportselection=False, activestyle="none",
                                     background=ui.PAPER, foreground=ui.INK, selectbackground=ui.TINT,
                                     selectforeground=ui.BLUE, selectborderwidth=0, font="TkDefaultFont",
                                     borderwidth=0, relief="flat", highlightthickness=1,
                                     highlightbackground=ui.LINE, highlightcolor=ui.BLUE)
        ui.scroll_when_needed(self.sheet_list)
        ui.scroll_when_needed(self.sheet_list, "x")
        self.sheet_list.pack(side="left", fill="both", expand=True)
        self.sheet_list.bind("<<ListboxSelect>>", self.on_sheet_click)
        body.add(left, weight=0)

        right = ttk.Frame(body, padding=(10, 0, 0, 0))
        # Its own row beside the sheet-list heading: a crowded toolbar clips its last widget first.
        ttk.Label(right, textvariable=self.viewport_text, style="Hint.TLabel").pack(side="top", anchor="e", pady=(2, 6))

        detail = ttk.Label(right, textvariable=self.detail_text, style="Status.TLabel", justify="left")
        detail.pack(side="bottom", fill="x", pady=(5, 0))
        ui.wrap_to(detail, right, 12)

        self.grid = GridView(
            right, self.store.get, self.store.is_loaded, self.store.is_selected, self.store.group_for,
            self.on_focus_cell, self.range_text.set, self.on_view, on_context_menu=self._show_context_menu,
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

        # Global shortcuts
        self.id_entry.bind("<Escape>", self.cancel_source)
        self.id_entry.bind("<Return>", lambda _e: self.on_id_submit())
        self.id_entry.bind("<<Paste>>", self._schedule_submit)
        root.bind("<Control-z>", self._on_undo_key)
        root.bind("<Control-Z>", self._on_undo_key)
        root.bind("<Control-y>", self._on_redo_key)
        root.bind("<Control-Y>", self._on_redo_key)
        # The grid's Ctrl+A otherwise consumes Ctrl+Shift+A before the toplevel binding.
        for widget in (self.grid.body, root):
            widget.bind("<Control-Shift-A>", self._on_approve_shortcut)
            widget.bind("<Control-Shift-a>", self._on_approve_shortcut)
        root.bind("<Alt-a>", self._on_approve_shortcut)
        root.bind("<Alt-A>", self._on_approve_shortcut)
        root.bind("<Control-Return>", self._on_confirm_shortcut)
        root.bind("<Control-f>", self.search_cells)
        root.bind("<Control-F>", self.search_cells)
        root.bind("<F1>", lambda _e: self.show_shortcuts() or "break")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Escape>", lambda _e: self.on_close())

        if self.suggestion.spreadsheet_id:
            self.id_text.set(self.suggestion.spreadsheet_id)
            if self.share:
                self.id_entry.configure(state="readonly")
                self.source_label.configure(text="対象ID")
                self.source_button.configure(text="対象固定", state="disabled")
                self.status.set("シート情報を自動で読み込んでいます…")
            self.submit_timer = self.root.after_idle(self.on_id_submit)
        else:
            self.id_entry.focus_set()

    def _entry_has_focus(self) -> bool:
        try:
            focused = self.root.focus_get()
        except (KeyError, tk.TclError):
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
        return None

    def active_suggestion(self) -> Suggestion:
        if self.suggestion.spreadsheet_id in (None, self.store.spreadsheet_id):
            return getattr(self, "_resolved_suggestion", None) or self.suggestion
        return Suggestion()

    def cancel_source(self, _event=None):
        if self.store.spreadsheet_id:
            self.id_text.set(self.store.spreadsheet_id)
            self.on_id_submit()
        return "break"

    def show_source(self):
        self.source_label.configure(text="スプレッドシート", style="CardHint.TLabel" if self.share else "Hint.TLabel")
        if self.book_title:
            self.book_title_label.configure(text=f"「{self.book_title}」")
            if not self.book_title_label.winfo_manager():
                self.book_title_label.pack(side="left", before=self.id_entry, padx=(0, 8))
        elif self.book_title_label.winfo_manager():
            self.book_title_label.pack_forget()
        self.id_entry.configure(state="readonly", style="Loaded.TEntry")
        if self.share:
            self.source_button.configure(text="対象固定", state="disabled")
        else:
            self.source_button.configure(text="切り替え", command=self.edit_source)

    def edit_source(self):
        if self.book_title_label.winfo_manager():
            self.book_title_label.pack_forget()
        self.id_entry.configure(state="normal", style="TEntry")
        self.source_label.configure(text="URL または ID", style="Strong.TLabel")
        self.source_button.configure(text="開く", command=self.on_id_submit, style="Primary.TButton")
        self.id_entry.focus_set()
        self.id_entry.selection_range(0, "end")

    # --- AI proposals panel ----------------------------------------------
    def _build_suggestions(self, parent) -> None:
        self.proposal = ttk.Frame(parent)
        self.proposal.pack(fill="x")
        parent.bind("<Configure>", self._fit_description, add="+")
        self.refresh_suggestions()

    def _fit_description(self, _event):
        box = self.description_box
        if box is None or box.winfo_width() <= 1:
            return
        # Keep the grid space available at minimum window height.
        extra = max(0, self.root.winfo_height() - self.root.minsize()[1])
        limit = 2 + extra // font.nametofont("TkDefaultFont", root=self.root).metrics("linespace")
        lines = box.count("1.0", "end", "displaylines")[0]
        height = min(lines, limit)
        if box.cget("height") != height:
            box.configure(height=height)
        if self.reason_button is not None:
            end = "3.0" if self.suggestion.purpose else "2.0"
            if box.count("1.0", end, "displaylines")[0] > height:
                self.reason_button.pack(side="left", padx=(0, 6))
            else:
                self.reason_button.pack_forget()

    def refresh_suggestions(self) -> None:
        self.description_box = None
        self.reason_button = None
        self.ignore_masks_button = None
        for child in self.proposal.winfo_children():
            child.destroy()
        s = self.active_suggestion()
        if self.suggestion.spreadsheet_id not in (None, self.store.spreadsheet_id) and self.store.spreadsheet_id:
            ttk.Label(self.proposal, text="スプレッドシートを切り替えたため，元のファイル用の提案範囲と保存名は使いません．",
                      style="Hint.TLabel").pack(anchor="w", pady=(0, 4))
        if not s.ranges and not s.description():
            return

        card = ttk.Frame(self.proposal, style="Card.TFrame", padding=(10, 7))
        card.pack(fill="x", pady=(0, 8))

        if s.ranges:
            row = ttk.Frame(card, style="CardRow.TFrame")
            row.pack(fill="x")
            ttk.Label(row, text="AIの提案", style="Proposal.TLabel",
                      background=ui.SUBTLE).pack(side="left", padx=(0, 8))
            choices = ttk.Combobox(row, state="readonly", width=10)
            self.range_choices = choices
            self.update_proposal_counts()

            def go(_event=None):
                if choices.current() >= 0:
                    self.show_suggested(s.ranges[choices.current()])

            def select_one():
                if choices.current() >= 0:
                    self.select_suggested_range(s.ranges[choices.current()])

            ttk.Button(row, text="全提案を追加", style="Primary.TButton",
                       command=self.approve_suggestion).pack(side="right")
            if s.groups or s.mask_rules:
                label = "AIの仮名化を使う" if self.ignore_proposed_masks else "AIの仮名化を無視"
                self.ignore_masks_button = ttk.Button(
                    row, text=label, style="Soft.TButton", command=self.toggle_ignore_proposed_masks,
                )
                self.ignore_masks_button.pack(side="right", padx=(0, 4))
            ttk.Button(row, text="この範囲を追加", style="Soft.TButton",
                       command=select_one).pack(side="right", padx=(0, 4))
            ttk.Button(row, text="移動", width=5, command=go).pack(side="right", padx=(0, 4))
            choices.pack(side="left", fill="x", expand=True, padx=(0, 6))
            choices.bind("<<ComboboxSelected>>", go)
            if s.reason:
                self.reason_button = ttk.Button(row, text="理由の全文", style="Soft.TButton",
                                                command=lambda: messagebox.showinfo("提案の理由", s.reason, parent=self.root))

        description = s.description()
        if description:
            desc_wrap = ttk.Frame(card, style="CardRow.TFrame")
            desc_wrap.pack(fill="x", pady=(5, 0))
            box = self.description_box = tk.Text(desc_wrap, font="TkDefaultFont", height=1,
                          wrap="char", padx=6, pady=3, borderwidth=0, relief="flat", bg=ui.SUBTLE, fg=ui.INK)
            ui.scroll_when_needed(box)
            box.insert("1.0", description)
            box.configure(state="disabled")
            box.bind("<Configure>", self._fit_description)
            box.pack(fill="x", expand=True)

    def update_proposal_counts(self):
        ranges = self.active_suggestion().ranges
        if not ranges or not hasattr(self, "range_choices"):
            return
        index = self.range_choices.current()
        self.range_choices.configure(values=[
            f"{i}. {area.a1}　{self.target_label} {sum(map(self.store.is_selected, proposal_keys((area,))))}/{area.size} 件"
            for i, area in enumerate(ranges, 1)
        ])
        self.range_choices.current(max(0, index))

    def _sync_proposal_choice(self, area):
        if area not in self.grid.proposals or not hasattr(self, "range_choices"):
            return
        ranges = self.grid.proposals
        index = self.range_choices.current()
        # Identical ranges can be separate feedback targets.
        if 0 <= index < len(ranges) and ranges[index] == area:
            return
        self.range_choices.current(ranges.index(area))

    # --- AI search proposals (separate from ranges and from the selection) ----
    def _build_search_suggestions(self, parent) -> None:
        self.search_proposal = ttk.Frame(parent)
        self.search_proposal.pack(fill="x")
        self._search_editors: dict[int, dict[str, tk.StringVar]] = {}
        self._search_buttons: dict[str, ttk.Button] = {}
        self.refresh_search_suggestions()

    def refresh_search_suggestions(self) -> None:
        if not hasattr(self, "search_proposal"):
            return
        for child in self.search_proposal.winfo_children():
            child.destroy()
        self._search_buttons = {}
        self._search_views = normalize_search_suggestions(self.suggestion.search_suggestions, self.sheets)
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
            return
        self._search_active = min(getattr(self, "_search_active", 0), len(self._search_views) - 1)
        card = ttk.Frame(self.search_proposal, style="Card.TFrame", padding=(10, 7))
        card.pack(fill="x", pady=(0, 8))
        header = ttk.Frame(card, style="CardRow.TFrame")
        header.pack(fill="x")
        ttk.Label(header, text="検索提案", style="Proposal.TLabel", background=ui.SUBTLE).pack(side="left", padx=(0, 8))
        ttk.Label(header, text=f"{len(self._search_views)} 件（選んで対象と条件を確認・修正してから開始）",
                  style="Hint.TLabel").pack(side="left")
        # One compact list plus one detail block: twelve proposals never squeeze the grid.
        self._search_list = tk.Listbox(
            card, height=min(len(self._search_views), 4), exportselection=False, selectmode="browse",
            activestyle="none", font="TkDefaultFont", highlightthickness=1,
            highlightbackground=ui.LINE, highlightcolor=ui.BLUE)
        ui.scroll_when_needed(self._search_list)
        for view in self._search_views:
            self._search_list.insert("end", view.summary() + (f"（{view.error}）" if view.error else ""))
        self._search_list.pack(fill="x", pady=(4, 0))
        self._search_list.bind("<<ListboxSelect>>", lambda _e: self._search_list_selected())
        self._search_detail = ttk.Frame(card, style="CardRow.TFrame")
        self._search_detail.pack(fill="x", pady=(4, 0))
        self._search_list.selection_set(self._search_active)
        self._search_list.see(self._search_active)
        self._rebuild_search_detail()
        self._sync_search_panel()

    def _search_list_selected(self) -> None:
        selection = self._search_list.curselection()
        if selection and selection[0] != self._search_active:
            self.select_search_suggestion(selection[0])

    def select_search_suggestion(self, index: int) -> None:
        if not 0 <= index < len(self._search_views):
            return
        self._search_active = index
        if hasattr(self, "_search_list"):
            self._search_list.selection_clear(0, "end")
            self._search_list.selection_set(index)
            self._search_list.see(index)
        self._rebuild_search_detail()
        self._sync_search_panel()

    def _rebuild_search_detail(self) -> None:
        if not hasattr(self, "_search_detail"):
            return
        for child in self._search_detail.winfo_children():
            child.destroy()
        self._search_buttons = {}
        if not self._search_views:
            return
        index = self._search_active
        view = self._search_views[index]
        editors = self._search_editors[index]
        row = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="対象", style="Hint.TLabel").pack(side="left", padx=(0, 4))
        ttk.Entry(row, textvariable=editors["area"], width=24).pack(side="left")
        ttk.Label(row, text="条件", style="Hint.TLabel").pack(side="left", padx=(8, 4))
        ttk.Entry(row, textvariable=editors["query"], width=16).pack(side="left")
        ttk.Combobox(row, textvariable=editors["mode"], state="readonly", width=10,
                     values=SEARCH_MODES).pack(side="left", padx=(4, 0))
        ttk.Label(row, text="追加列", style="Hint.TLabel").pack(side="left", padx=(8, 4))
        ttk.Entry(row, textvariable=editors["columns"], width=12).pack(side="left")
        row2 = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        row2.pack(fill="x", pady=(3, 0))
        self._search_status_var = tk.StringVar(self.root, value=self._search_status_text(index, view))
        ttk.Label(row2, textvariable=self._search_status_var, style="Hint.TLabel").pack(side="left")
        buttons = {
            "start": ttk.Button(row2, text="検索を開始", style="Soft.TButton",
                                command=lambda i=index: self.start_search_suggestion(i)),
            "cancel": ttk.Button(row2, text="検索中止", command=lambda i=index: self.cancel_search_suggestion(i)),
            "goto": ttk.Button(row2, text="移動", width=5,
                               command=lambda i=index: self._goto_selected_search_match(i)),
            "add_selected": ttk.Button(row2, text="選んだ行を追加", style="Soft.TButton",
                                       command=lambda i=index: self.add_selected_search_result_columns(i)),
            "add_all": ttk.Button(row2, text="全一致行を追加",
                                  command=lambda i=index: self.add_search_result_columns(i)),
        }
        for name in ("add_all", "add_selected", "goto", "cancel", "start"):
            buttons[name].pack(side="right", padx=(4, 0) if name != "add_all" else 0)
        self._search_buttons = buttons
        ttk.Label(self._search_detail, text="一致した行（選ぶと移動します）", style="Hint.TLabel").pack(
            anchor="w", pady=(4, 0))
        result_frame = ttk.Frame(self._search_detail, style="CardRow.TFrame")
        result_frame.pack(fill="x")
        self._search_results = tk.Listbox(
            result_frame, height=5, selectmode="multiple", exportselection=False, activestyle="none",
            font="TkDefaultFont", highlightthickness=1, highlightbackground=ui.LINE, highlightcolor=ui.BLUE)
        ui.scroll_when_needed(self._search_results)
        self._search_results.pack(side="left", fill="x", expand=True)
        self._search_results.bind("<<ListboxSelect>>", lambda _e: self._search_results_selected())
        self._search_result_keys: list = []
        self._refresh_search_results()

    def _refresh_search_results(self) -> None:
        if not hasattr(self, "_search_results"):
            return
        index = self._search_active
        run = self._search_runs.get(index)
        keys = sorted(run.matches) if run else []
        self._search_result_keys = keys
        self._search_results.delete(0, "end")
        for key in keys:
            candidate = run.matches[key]
            self._search_results.insert("end", f"{key[0]}!{cell(*key[1:])}　{one_line(candidate.display_value, 48)}")
        chosen = self._search_result_selection.get(index, set())
        self._search_results_active = False
        try:
            for position, key in enumerate(keys):
                if key in chosen:
                    self._search_results.selection_set(position)
        finally:
            self._search_results_active = True

    def _search_results_selected(self) -> None:
        if getattr(self, "_search_results_active", True) is False:
            return
        chosen = {self._search_result_keys[i] for i in self._search_results.curselection()}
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
        editors = getattr(self, "_search_editors", {}).get(index)
        if editors is None:
            return base
        try:
            area = parse_range(editors["area"].get().strip(), max_cells=None)
        except ValueError:
            return replace(base, error="検索範囲はシート指定の1列のA1範囲で入力してください．")
        column_text = editors["columns"].get().replace("，", ",").replace("、", ",").replace(" ", "").upper()
        if column_text:
            try:
                columns = parse_result_columns(column_text)
            except ValueError:
                return replace(base, error="追加する列は，A,F のような列文字で入力してください．")
        else:
            columns = ()
        edited = SearchSuggestion(area, editors["mode"].get(), editors["query"].get(), columns)
        return normalize_search_suggestions([edited], self.sheets)[0]

    def _search_status_text(self, index: int, view=None) -> str:
        view = view if view is not None else self._search_views[index]
        if view.error:
            return view.error
        run = self._search_runs.get(index)
        if run is None:
            return "未開始（対象と条件を確認して開始してください）"
        done, total, found = run.progress
        if run.is_running:
            return f"検索中… {done}/{total} バッチ，一致 {found} 件"
        if run.is_complete:
            return "完了しました．一致するセルはありません（全範囲を検索済み）" if not found else f"完了しました．一致 {found} 件"
        if run.error == "中止":
            return f"中止しました（{done}/{total} バッチまで）。一致 {found} 件は暫定です"
        return f"途中で失敗しました（{done}/{total} バッチ）。一致 {found} 件は暫定です"

    def _sync_search_panel(self) -> None:
        if getattr(self, "_screen_closing", False) or not getattr(self, "_search_views", None):
            return
        try:
            index = self._search_active
            view = self._search_views[index]
            run = self._search_runs.get(index)
            effective = self._edited_search_view(index)
            changed = run is not None and effective != view
            if hasattr(self, "_search_status_var"):
                status = self._search_status_text(index, effective)
                if changed and effective.valid and not run.is_running:
                    status = "検索提案を編集しました．変更後の条件で検索してください．"
                self._search_status_var.set(status)
            if hasattr(self, "_search_list"):
                for position, item in enumerate(self._search_views):
                    text = item.summary() + (f"（{item.error}）" if item.error else "")
                    if self._search_list.get(position) != text:
                        self._search_list.delete(position)
                        self._search_list.insert(position, text)
                if self._search_list.curselection() != (index,):
                    self._search_list.selection_set(index)
                    self._search_list.see(index)
            busy = self._search_pending() or self._batch_job is not None or self._selection_job is not None
            start_ok = (effective.valid and self.store.spreadsheet_id is not None
                        and self._sheet_by_title(effective.area.sheet) is not None and not busy)
            chosen = {key for key in self._search_result_selection.get(index, set())
                      if run is not None and key in run.matches}
            addable = run is not None and not run.is_running and not changed and bool(view.result_columns)
            states = {
                "start": "normal" if start_ok else "disabled",
                "cancel": "normal" if run is not None and run.is_running else "disabled",
                "goto": "normal" if chosen else "disabled",
                "add_selected": "normal" if addable and chosen else "disabled",
                "add_all": "normal" if addable and run.matches else "disabled",
            }
            for name, state in states.items():
                button = self._search_buttons.get(name)
                if button is not None:
                    button.configure(state=state)
        except tk.TclError:
            return

    def _active_search_run(self):
        for index, run in (getattr(self, "_search_runs", None) or {}).items():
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
        if not 0 <= index < len(self._search_views):
            return
        view = self._edited_search_view(index)
        if view.error:
            self.status.set(view.error)
            if index == self._search_active and hasattr(self, "_search_status_var"):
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
        self.grid.set_matches(())
        button = getattr(self, "cancel_load_button", None)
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
        if run is None or self.fetching or getattr(self, "_screen_closing", False):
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
        epoch = getattr(self, "read_epoch", "") or self.store.epoch or str(self.request_id)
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
            lambda result, exc: self._search_batch_loaded(token, index, run, generation, spreadsheet_id, batch, epoch, result, exc),
        )
        return True

    def _search_batch_loaded(self, token, index, expected_run, generation, spreadsheet_id, batch, epoch, matched, exc) -> None:
        if getattr(self, "_search_token", None) is token:
            self._search_token = None
            self.fetching = False
            self.loading_box = None
            self.loading_epoch = None
        run = self._search_runs.get(index)
        current_epoch = getattr(self, "read_epoch", "")
        if (run is not expected_run or run.generation != generation or not run.is_running
                or getattr(self, "_screen_closing", False)
                or (epoch and current_epoch and epoch != current_epoch)
                or spreadsheet_id != self.store.spreadsheet_id):
            self._fetch_view()       # the fetch slot is free again: resume view or pending search
            self._advance_search()
            return  # stale response from a cancelled or superseded search
        if exc is not None:
            # Fetch and match both ran in the worker; the run stays incomplete, never "no matches".
            run.fail(generation, str(exc) if isinstance(exc, ValueError) else describe_error(exc))
            self._finish_search(index)
            self._fetch_view()
            return
        if not run.accept(generation, batch, matched):
            self._fetch_view()
            self._advance_search()
            return
        found = {key for item in self._search_runs.values() for key in item.matches}
        self.grid.set_matches(found)
        self.grid.refresh()
        self._refresh_search_results()
        self._sync_search_panel()
        if run.is_complete:
            self._finish_search(index)
            return
        # The visible window keeps priority: _fetch_view reads it first and the
        # search resumes from its completion hook when nothing there is unread.
        self._fetch_view()
        self._advance_search()

    def _finish_search(self, index: int) -> None:
        button = getattr(self, "cancel_load_button", None)
        if button is not None:
            button.configure(text="読み込み中止")
        self._show_cancel_load(False)
        self._refresh_search_results()
        self._sync_search_panel()
        run = self._search_runs.get(index)
        if run is not None and not getattr(self, "_screen_closing", False):
            self.status.set(self._search_status_text(index))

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
        chosen = {key: run.matches[key] for key in (run.matches if keys is None else keys) if key in run.matches}
        if not chosen:
            self.status.set("追加する一致行がありません．一覧で一致行を選んでください．")
            return
        result_keys = view.result_keys(chosen)
        if not result_keys:
            self.status.set("追加する列が指定されていません．一致の表示だけを残します．")
            return
        self._add_ranges(result_ranges(result_keys))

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
                    f"AIの仮名化提案を無視します（{len(cleared)} 件の仮名化を解除．Ctrl+Z で元に戻せます）"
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

    def _existing_mask_conflicts(self, areas, mask_proposal: Suggestion) -> set[tuple[str, int, int]]:
        target_keys = {key for area in areas for key in self.store.selectable_keys_in(area)}
        conflicts: set[tuple[str, int, int]] = set()
        for key, name in self.store.mask_targets(mask_proposal.groups).items():
            if key in target_keys and self.store.is_masked(key) and self.store.group_for(key) != name:
                conflicts.add(key)
        for rule_area, group, mode, query in mask_proposal.mask_rules:
            for key in target_keys:
                if not rule_area.contains(key) or not self.store.is_masked(key) or self.store.group_for(key) == group:
                    continue
                candidate = self.store.get(*key)
                if not candidate or candidate.value_type not in ("string", "number"):
                    continue
                if mode == "正規表現":
                    conflicts.add(key)
                elif (mode == "完全一致" and str(candidate.value) == query) or (
                    mode == "部分一致" and query in str(candidate.value)
                ):
                    conflicts.add(key)
        return conflicts

    def _add_ranges(self, areas, *, mask_proposal=None) -> None:
        def finish():
            overwrite_masks = True
            if mask_proposal is not None:
                conflicts = self._existing_mask_conflicts(areas, mask_proposal)
                if conflicts:
                    choice = messagebox.askyesnocancel(
                        "仮名化の上書き確認",
                        f"提案範囲に既に別の仮名化が設定されたセルが {len(conflicts)} 件あります．\n"
                        "AIの仮名化提案で上書きしますか？\n"
                        "（「いいえ」を選ぶと既存の仮名化を残して追加します）",
                        parent=self.root,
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
            self._selection_job = {"chunks": chunks, "index": 0, "added": 0, "masked": 0, "processed": 0,
                                   "total": sum(a.size for a in chunks),
                                   "selected": 0, "label": label, "mask": mask_proposal,
                                   "overwrite_masks": overwrite_masks,
                                   "rules": mask_proposal.mask_rules if mask_proposal else (),
                                   "rule_index": 0, "rule_chunk": 0, "timer": None}
            button = getattr(self, "cancel_load_button", None)
            if button is not None:
                button.configure(text="追加中止")
            self._show_cancel_load(True)
            self._add_next_selection_chunk()

        label = "，".join(a.a1 for a in areas[:2]) + (" ほか" if len(areas) > 2 else "")
        self._load_ranges_then(areas, finish, label=label)

    def _add_next_selection_chunk(self) -> None:
        job = getattr(self, "_selection_job", None)
        if job is None or getattr(self, "_screen_closing", False):
            return
        if job["index"] >= len(job["chunks"]):
            self._apply_regex_masks(job)
            return
        area = job["chunks"][job["index"]]
        self.store.include_loaded_blanks(area)
        keys = set(self.store.selectable_keys_in(area))
        job["added"] += self.store.set_selected(keys, True)
        overwrite = job.get("overwrite_masks", True)
        if job["mask"]:
            self.store.apply_groups({
                key: name for key, name in self.store.mask_targets(job["mask"].groups).items()
                if key in keys and (overwrite or not self.store.is_masked(key))
            }, proposed=True)
        job["selected"] += len(keys)
        for rule_area, group, mode, query in job["rules"]:
            if mode == "正規表現":
                continue
            matcher = query.__eq__ if mode == "完全一致" else lambda value, q=query: q in value
            matches = {}
            for key in keys:
                if not overwrite and self.store.is_masked(key):
                    continue
                candidate = self.store.get(*key)
                if (rule_area.contains(key) and candidate and candidate.value_type in ("string", "number")
                        and matcher(str(candidate.value))):
                    matches[key] = group
            self.store.apply_groups(matches, proposed=True)
        job["masked"] += sum(self.store.is_masked(key) for key in keys)
        job["index"] += 1
        job["processed"] += area.size
        self.status.set(f"{job['label']} を追加中…（{job['processed']:,}/{job['total']:,} セル）")
        if job["index"] >= len(job["chunks"]):
            self._apply_regex_masks(job)
        else:
            if job["total"] <= 5000:
                self._add_next_selection_chunk()
            else:
                job["timer"] = self.root.after(1, self._add_next_selection_chunk)

    def _apply_regex_masks(self, job) -> None:
        from .regex_search import match_indices

        if self._selection_job is not job or getattr(self, "_screen_closing", False):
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
                if (chunk.sheet != area.sheet or chunk.last_row < area.first_row or area.last_row < chunk.first_row
                        or chunk.last_col < area.first_col or area.last_col < chunk.first_col):
                    continue
                keys = [key for key in self.store.selectable_keys_in(chunk) if area.contains(key)
                        and self.store.get(*key).value_type in ("string", "number")]
                values = [str(self.store.get(*key).value) for key in keys]
                if not values:
                    continue
                self.status.set(f"{job['label']} の仮名化条件を照合中…")

                def complete(indices, exc, *, current=job, matched_keys=keys, name=group):
                    if self._selection_job is not current or getattr(self, "_screen_closing", False):
                        return
                    if exc is not None:
                        self.cancel_batch_load(quiet=True)
                        self.refresh_selection()
                        detail = str(exc) if isinstance(exc, ValueError) else "仮名化条件を照合できませんでした．"
                        self.status.set(f"追加と仮名化を元に戻しました．{detail}")
                        return
                    overwrite = current.get("overwrite_masks", True)
                    matches = {
                        matched_keys[index]: name for index in indices
                        if overwrite or not self.store.is_masked(matched_keys[index])
                    }
                    current["masked"] += sum(not self.store.is_masked(key) for key in matches)
                    self.store.apply_groups(matches, proposed=True)
                    current["timer"] = self.root.after(1, lambda: self._apply_regex_masks(current))

                try:
                    self.worker.submit(lambda pattern=query, vals=values: match_indices(pattern, vals), complete)
                except Exception as exc:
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
        if not getattr(self, "_screen_closing", False):
            button = getattr(self, "cancel_load_button", None)
            if button is not None:
                button.configure(text="読み込み中止")
            self._show_cancel_load(False)
            self.refresh_selection()
            self.status.set(f"{job['label']}：{self.target_label}に {job['added']} 件追加．範囲内の対象は計 {job['selected']} 件"
                            f"（仮名 {job['masked']} 件）．Ctrl+Z で元に戻せます．")

    def _open_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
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
        if getattr(self, "_selection_job", None) is not None:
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
        if self._batch_job or getattr(self, "_selection_job", None):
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
        self._travel_history(self._undo_stack, self._redo_stack,
                             "直前の追加・除外または仮名化の変更を元に戻しました．")

    def redo(self) -> None:
        self._travel_history(self._redo_stack, self._undo_stack, "操作をやり直しました")

    # --- loading & batch async fetching ----------------------------------
    def _client(self):
        if self.client is None:
            self.client = self.client_factory()
        return self.client

    def _sheet_by_title(self, title: str) -> SheetInfo | None:
        return next((s for s in self.sheets if getattr(s, "title", None) == title and getattr(s, "has_grid", False)), None)

    def _sheet_bounds(self) -> dict[str, tuple[int, int]]:
        return {s.title: (s.rows, s.cols) for s in self.sheets if s.has_grid}

    def _next_request(self) -> int:
        self.request_id += 1
        return self.request_id

    def _busy(self, message: str) -> None:
        self.status.set(message)
        self.root.configure(cursor="watch")

    def _idle(self, message: str) -> None:
        self.status.set(message)
        self.root.configure(cursor="")

    def _schedule_submit(self, event):
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
        self.submit_timer = self.root.after(60, self.on_id_submit)

    def on_id_submit(self) -> None:
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
            self.submit_timer = None
        token = self._next_request()
        self.retry_id = None
        self.cancel_batch_load(quiet=True)
        if hasattr(self, "_prefetch_queue"):
            self._prefetch_queue.clear()
        self.set_retry(bool(self.failed_box))
        text = self.id_text.get()
        spreadsheet_id = extract_spreadsheet_id(text)
        if self.share and self.suggestion.spreadsheet_id and spreadsheet_id != self.suggestion.spreadsheet_id:
            self._idle("依頼された対象IDを変更できません．")
            return
        if spreadsheet_id is None:
            self._idle("IDまたはURLの形式が正しくありません．URLは /spreadsheets/d/ を含むものを指定してください．")
            return
        if spreadsheet_id == self.store.spreadsheet_id and self.sheets:
            self.id_text.set(spreadsheet_id)
            self.show_source()
            self._idle("読み込み済みのスプレッドシートを表示しています．")
            return
        if self.store.count and not messagebox.askokcancel(
            "スプレッドシートの切り替え", f"別のスプレッドシートを読み込むと，選択中の {self.store.count} 件が破棄されます．続けますか？", parent=self.root,
        ):
            self.id_text.set(self.store.spreadsheet_id)
            self.show_source()
            self._idle("切り替えを取り消しました．")
            return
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
            self._idle(describe_error(exc))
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
        self.store.reset(spreadsheet_id, [sheet.title for sheet in sheets], epoch=self.read_epoch,
                         sheet_ids={sheet.title: sheet.id for sheet in sheets if sheet.id >= 0})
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
        self._resolved_suggestion = resolve_suggestion(self.suggestion, sheets)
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
        first = next((i for i, sheet in enumerate(sheets) if sheet.has_grid and not sheet.hidden),
                     next((i for i, sheet in enumerate(sheets) if sheet.has_grid), None))
        if first is None:
            self._idle("セルを持つシートがありません．")
            return
        self._idle(f"シート {len(sheets)} 枚を読み込みました．")
        suggested_list = [r for r in self.active_suggestion().ranges
                          if any(s.title == r.sheet and s.has_grid for s in sheets)]
        if suggested_list:
            # Queue remaining proposed ranges for quiet background prefetch once view settles.
            self._prefetch_queue = list(suggested_list[1:])
            first_sug = suggested_list[0]
            if hasattr(self, "range_choices"):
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
        keys = (k for area in areas for k in self.store.selected_keys_in(area)
                if not blanks_only or self.store.get(*k).value_type == "blank")
        self._exclude(keys, blanks_only)

    def _exclude(self, keys, blanks_only=False):
        self.cancel_batch_load(quiet=True)
        self._begin_undo()
        removed = self.store.set_selected(keys, False)
        self._commit_undo()
        self.refresh_selection()
        target = "選択範囲の空欄を" if blanks_only else ""
        self.status.set(f"{self.target_label}から{target} {removed} 件除外しました．Ctrl+Z で元に戻せます．")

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
        self.status.set(f"シート「{sheet_title}」の {count} 件を除外しました．Ctrl+Z で戻せます．")

    def _load_ranges_then(self, areas: list[CellRange], on_complete, *, label: str, action=None, parent=None) -> None:
        """Ensure every block overlapping `areas` is loaded, then invoke `on_complete`."""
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
            rows = max(1, sheet.rows or self.grid.n_rows)
            cols = max(1, sheet.cols or self.grid.n_cols)
            missing_tiles += self.store.missing_tile_count(area, rows, cols)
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
            ):
                self.status.set("読み込みを取り消しました．")
                return
            if token != self._batch_token or not self.root.winfo_exists() or self.store.spreadsheet_id != spreadsheet_id:
                return
        self._batch_job = {
            "spreadsheet_id": spreadsheet_id,
            "areas": list(areas),
            "on_complete": on_complete,
            "label": label,
            "done_blocks": 0,
        }
        self._show_cancel_load(True)
        if not self.fetching:
            self._advance_batch_or_view()

    def _show_cancel_load(self, visible: bool) -> None:
        if getattr(self, "_screen_closing", False):
            return
        btn = getattr(self, "cancel_load_button", None)
        if btn is None:
            return
        self.save_button.configure(state="normal" if self.store.count and not visible
                                   and self._selection_job is None else "disabled")
        if visible:
            if not btn.winfo_manager():
                btn.pack(side="right", before=self.notice_label, padx=(6, 0))
        else:
            if btn.winfo_manager():
                btn.pack_forget()

    def cancel_batch_load(self, *, quiet: bool = False) -> None:
        had_job = (getattr(self, "_batch_job", None) is not None or getattr(self, "_selection_job", None) is not None
                   or self._search_pending())
        selection = getattr(self, "_selection_job", None)
        if selection:
            if selection.get("timer"):
                self.root.after_cancel(selection["timer"])
            self._selection_job = None
            delta = self.store.end_change()
            if delta:
                self.store.apply_delta(delta)
            if not getattr(self, "_screen_closing", False) and getattr(self, "cancel_load_button", None) is not None:
                self.cancel_load_button.configure(text="読み込み中止")
        _search_index, search_run = self._active_search_run()
        if search_run is not None:
            search_run.cancel()
            if not getattr(self, "_screen_closing", False) and getattr(self, "cancel_load_button", None) is not None:
                self.cancel_load_button.configure(text="読み込み中止")
            self._sync_search_panel()
        self._batch_job = None
        if hasattr(self, "_batch_token"):
            self._batch_token += 1
        self._show_cancel_load(False)
        if had_job and not quiet:
            if not getattr(self, "_screen_closing", False):
                self.refresh_selection()
                self._idle("操作を中止しました．開始前の状態に戻しました．読み込み済みのセルは使えます．")

    def _next_batch_box(self) -> CellRange | None:
        job = self._batch_job
        if not job or job["spreadsheet_id"] != self.store.spreadsheet_id:
            return None
        for area in job["areas"]:
            sheet = self._sheet_by_title(area.sheet)
            if sheet is None:
                continue
            rows = max(1, sheet.rows or self.grid.n_rows)
            cols = max(1, sheet.cols or self.grid.n_cols)
            box = self.store.plan(area, rows, cols)
            if box is not None:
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
                    self.store.spreadsheet_id, box,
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
        if self.view_timer is not None:
            self.root.after_cancel(self.view_timer)
        self.view_timer = self.root.after(self.fetch_delay, self._fetch_view)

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
                "一覧を再試行", f"次のスプレッドシートの読み込みを再試行しますか？\n{self.retry_id}", parent=self.root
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
        wanted = replace(window, first_row=max(1, window.first_row - PREFETCH_ROWS),
                         last_row=min(self.grid.n_rows, window.last_row + PREFETCH_ROWS))
        box = self.store.plan(wanted, self.grid.n_rows, self.grid.n_cols)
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
            rows = max(1, sheet.rows or self.grid.n_rows)
            cols = max(1, sheet.cols or self.grid.n_cols)
            pbox = self.store.plan(area, rows, cols)
            if pbox is None or pbox == self.failed_box:
                self._prefetch_queue.pop(0)
                continue
            self._read_box(spreadsheet_id, pbox)
            return

    def _read_box(self, spreadsheet_id, box, *, progress: str | None = None) -> None:
        self.fetching = True
        self.loading_box = box
        epoch = getattr(self, "read_epoch", "") or self.store.epoch or str(self.request_id)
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
        current_epoch = getattr(self, "read_epoch", "")
        if epoch is not None and current_epoch and epoch != current_epoch:
            if getattr(self, "loading_epoch", None) == epoch:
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
            cancelled = getattr(self, "_batch_job", None) is not None
            self.grid.refresh()
            self.cancel_batch_load(quiet=True)
            self.set_retry(True)
            self.refresh_detail()
            hint = " 操作を中止しました．再試行後，もう一度操作してください．" if cancelled else ""
            self._idle(f"{box.sheet} {box.cells_a1}：{describe_error(exc)}{hint}")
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
        menu.add_command(label=f"{col_name}{row} を除外", command=lambda: self.select_range_input(select=False))
        menu.add_separator()
        menu.add_command(label=f"{col_name} 列を選択範囲にする", command=lambda: self.range_text.set(col_name))
        menu.add_command(label=f"{row} 行を選択範囲にする", command=lambda: self.range_text.set(str(row)))
        menu.add_command(label="このシート全体を選択範囲にする（Ctrl+A）", command=self.grid._corner_click)
        menu.add_separator()
        menu.add_command(label=f"{col_name} 列を仮名化", command=lambda: self._quick_mask(col_name))
        menu.add_command(label=f"{row} 行を仮名化", command=lambda: self._quick_mask(str(row)))
        menu.add_command(label=f"{col_name}{row} の仮名化を解除", command=lambda: self.change_mask(clear=True))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _quick_mask(self, target: str) -> None:
        self.range_text.set(target)
        self.change_mask()

    def show_shortcuts(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("操作一覧")
        dialog.transient(self.root)
        box = ttk.Frame(dialog, padding=18)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="キーボードとマウスの操作", style="Title.TLabel").pack(anchor="w", pady=(0, 10))
        items = (
            ("クリック / ドラッグ", "橙枠の選択範囲を変更（共有対象は変わりません）"),
            ("Shift + クリック / 矢印", "選択範囲の矩形を伸縮"),
            ("Ctrl + クリック", "セル，行，列を追加．橙枠内のセルは枠から外す"),
            ("Ctrl + ドラッグ", "離れた範囲を橙枠に追加"),
            ("Esc / Ctrl+F", "橙枠を解除 / 追加済みのセルを元の値で検索"),
            ("検索提案", "内容を確認して開始．一致の表示だけでは選択されず，指定列を追加したときだけ読み込んで選択します"),
            ("Space", "フォーカス中のセルを選択範囲にする"),
            ("列 / 行見出しクリック", "列・行を選択範囲にする（Shiftで複数）"),
            ("列見出し境界ドラッグ", "その列の幅だけを変更（ダブルクリックで戻す）"),
            ("左上「全範囲」／Ctrl+A", "現在のシート全体を選択範囲にする"),
            ("Insert / Delete", "選択範囲を追加／除外（提案セルの見送り，表にフォーカス時）"),
            ("Ctrl+Shift+A / Alt+A", "全提案を追加（AIの仮名化提案も適用）"),
            ("範囲入力 + Enter", "先頭へ移動．Shift+Enter は追加"),
            ("Ctrl+Z / Ctrl+Y", "選択・仮名化操作を元に戻す／やり直す"),
            ("右クリック", "列・行・シート選択や仮名化のメニューを表示"),
            ("Ctrl+Enter", "確認画面へ進む"),
        )
        ttk.Button(box, text="閉じる", style="Primary.TButton", command=dialog.destroy).pack(side="bottom", anchor="e", pady=(12, 0))
        for key, desc in items:
            row = ttk.Frame(box)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=key, style="Strong.TLabel", width=24).pack(side="left")
            ttk.Label(row, text=desc, style="Hint.TLabel").pack(side="left", fill="x", expand=True)
        dialog.update_idletasks()
        width, height = dialog.winfo_reqwidth(), dialog.winfo_reqheight()
        ui.fit_window(dialog, width, height, min_width=width, min_height=height)
        dialog.bind("<Escape>", lambda _e: dialog.destroy())
        dialog.grab_set()
        dialog.focus_force()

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
        dialog = tk.Toplevel(self.root)
        dialog.title("セルを検索")
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=14)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="「選択範囲」は未追加のセルも検索します．操作は一致した全セルに適用されます．").pack(anchor="w")
        bar = ttk.Frame(panel)
        bar.pack(fill="x", pady=8)
        query = tk.StringVar(dialog)
        mode = tk.StringVar(dialog, "部分一致")
        scope = tk.StringVar(dialog, self.target_label + "全体" if self.store.count else "選択範囲")
        entry = ttk.Entry(bar, textvariable=query, width=24)
        entry.pack(side="left", fill="x", expand=True)
        for var, options in ((mode, ("部分一致", "完全一致", "正規表現")),
                             (scope, (self.target_label + "全体", "開始時のシート", "選択範囲"))):
            ttk.Combobox(bar, state="readonly", textvariable=var, values=options,
                         width=14).pack(side="left", padx=(6, 0))
        result = ttk.Label(panel, text="検索語を入力して Enter を押してください．", style="Strong.TLabel")
        result.pack(anchor="w")
        original = tk.StringVar(dialog)
        ttk.Entry(panel, textvariable=original, state="readonly").pack(fill="x", pady=6)
        actions = ttk.Frame(panel)
        actions.pack(fill="x")
        hits = []
        originals = {}
        index = 0
        search_generation = 0

        def reset(*_):
            nonlocal search_generation
            search_generation += 1
            hits.clear()
            self.grid.matches.difference_update(originals)
            originals.clear()
            self.grid._schedule()
            result.configure(text="検索語を入力して Enter を押してください．")
            original.set("")
            for button in actions.winfo_children():
                button.configure(state="disabled")

        def unchanged():
            # Loading a new viewport can drop a cell whose original value changed.
            if any(self.store.get(*key) != originals[key] for key in hits):
                reset()
                result.configure(text="検索したセルの内容が変わりました．もう一度検索してください．")
                return False
            return bool(hits)

        def move(step):
            nonlocal index
            if not unchanged():
                return
            index = (index + step) % len(hits)
            sheet, row, col = hits[index]
            if self.current.title != sheet:
                self._open_sheet(self._sheet_by_title(sheet), (row, col))
            self.grid.move_to(row, col)
            result.configure(text=f"{len(hits)} 件中 {index+1} 件目　{sheet}　{cell(row, col)}")
            original.set(stored_text(self.store.get(*hits[index])))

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
            result.configure(text="検索中… 閉じると検索結果は破棄されます．")

            def searched(found, exc):
                nonlocal index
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
                if not hits:
                    result.configure(text="一致するセルはありません．")
                    return
                self.grid.matches.update(hits)
                for button in actions.winfo_children():
                    button.configure(state="normal")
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
                self._load_ranges_then(search_areas, submit, label=target, action="検索", parent=dialog)
            elif search_areas is None:
                submit()
            else:
                result.configure(text="検索する範囲を指定し直してください．")

        def close(_event=None):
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
            if not unchanged():
                return
            try:
                name = group_name(group.get()) if action == "仮名化" else None
            except ValueError as exc:
                result.configure(text=str(exc))
                return
            close()
            if action == "除外":
                self._exclude(hits)
            else:
                self._apply_mask(dict.fromkeys(hits, name), name is None, ["検索に一致したセル"], False)

        ttk.Button(bar, text="検索", command=find).pack(side="left", padx=(6, 0))
        for label, step in (("前へ", -1), ("次へ", 1)):
            ttk.Button(actions, text=label, command=lambda n=step: move(n)).pack(side="left")
        for action in ("仮名化", "元の値に戻す", "除外"):
            ttk.Button(actions, text="一致したセルを" + action, command=lambda a=action: apply(a)).pack(side="left", padx=2)
        footer = ttk.Frame(panel)
        footer.pack(fill="x", pady=(10, 0))
        ttk.Label(footer, text="仮名グループ").pack(side="left")
        group = ttk.Combobox(footer, values=self.group.cget("values"))
        group.set(self.group.get())
        group.pack(side="left", padx=6)
        ttk.Button(footer, text="閉じる", command=close).pack(side="right")
        for var in (query, mode, scope):
            var.trace_add("write", reset)
        reset()
        entry.bind("<Return>", find)
        dialog.bind("<Escape>", close)
        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.grab_set()
        entry.focus_set()
        return "break"

    def change_mask(self, *, clear=False, all_sheets=False) -> None:
        if self._batch_job or self._selection_job:
            self.status.set("処理が完了するか，中止してから仮名化してください．")
            return
        try:
            name = None if clear else group_name(self.group.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return
        ranges = [None] if all_sheets else self._parse_range_entry()
        if not ranges:
            return
        names = ["全シート" if all_sheets else self.range_text.get()]
        if not clear:
            names.append(f"グループ：{name}")

        def apply():
            targets = self.store.mask_targets([(area, name) for area in ranges])
            self._apply_mask(targets, clear, names, all_sheets)

        if clear or all_sheets:
            apply()
        else:
            self._load_ranges_then(ranges, apply, label=names[0], action="仮名化")

    def _apply_mask(self, targets, clear, names, confirm):
        changed = {k: v for k, v in targets.items() if self.store.group_for(k) != v or self.store.is_proposed_mask(k)}
        if not changed:
            self.status.set(f"変更はありません．仮名化できるのは，選択範囲内の文字列と数値です．")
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
            if not messagebox.askokcancel("仮名化の確認", text, parent=self.root):
                return
        self._begin_undo()
        self.store.apply_groups(changed)
        self._commit_undo()
        if len(set(changed.values())) == 1 and not clear:
            self.group.set(next(iter(changed.values())))
        self.refresh_selection()
        if clear:
            self.status.set(f"{len(changed)} 件の仮名化を解除しました（Ctrl+Z で元に戻せます）")
        else:
            self.status.set(f"{len(changed)} 件を仮名化しました．{self.target_label}は変わりません（Ctrl+Z で戻せます）")

    def read_state(self, key):
        if self.loading_box and self.loading_box.contains(key):
            return "読み込み中"
        if self.failed_box and self.failed_box.contains(key):
            return "取得失敗"
        return "未取得"

    def on_focus_cell(self, sheet: str, row: int, col: int, candidate: Candidate | None) -> None:
        self.detail_key = (sheet, row, col)
        name = f"{one_line(sheet, 24)}!{cell(row, col)}"
        if candidate is None and not self.store.is_loaded(sheet, row, col):
            for box, label in ((self.loading_box, "読み込み中"), (self.failed_box, "読み込み失敗．再試行してください")):
                if box and box.sheet == sheet and box.first_row <= row <= box.last_row and box.first_col <= col <= box.last_col:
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
            self.detail_text.set(f"{name} ｜ {plan} ｜ {SOURCE_LABELS[candidate.source]}・{TYPE_LABELS[candidate.value_type]}"
                                 f" ｜ 元の値 {one_line(stored_text(candidate), 60)}")

    def refresh_detail(self) -> None:
        if self.detail_key:
            self.on_focus_cell(*self.detail_key, self.store.get(*self.detail_key))

    def refresh_selection(self) -> None:
        self.update_proposal_counts()
        self.grid.aliases = self.store.aliases()
        groups = [DEFAULT_GROUP] + [name for _, name in self.active_suggestion().groups]
        groups.extend(sorted({name for _, name in self.store.selected_keys() if name}))
        self.group.configure(values=list(dict.fromkeys(groups)))
        self.refresh_detail()
        count = self.store.count
        detail = []
        if count:
            detail.append(f"{self.store.sheet_count} シート")
            masked = self.store.masked_count
            if masked:
                detail.append(f"仮名化 {masked}")
            areas = self.active_suggestion().ranges
            if areas:
                outside = count - sum(map(self.store.is_selected, proposal_keys(areas)))
                if outside:
                    detail.append(f"提案外 {outside}")
        self.count_text.set(f"{self.target_label} {count} 件" + (f"（{'，'.join(detail)}）" if detail else ""))
        self.save_button.configure(state="normal" if count and not self._batch_job
                                   and not getattr(self, "_selection_job", None) else "disabled")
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
                + ("（非表示）" if sheet.hidden else "")
                + (f"   ✓{count}" if count else "")
            )
            self.sheet_list.insert("end", label)
            if not sheet.has_grid:
                self.sheet_list.itemconfig(index, fg="#999999")
        if self.current is not None:
            for index, sheet in enumerate(self.sheets):
                if sheet.title == self.current.title:
                    self.sheet_list.selection_set(index)
                    self.sheet_list.see(index)

    def clear_all(self) -> None:
        self.cancel_batch_load(quiet=True)
        if not self.store.count:
            return
        self._begin_undo()
        removed = self.store.count
        self.store.clear()
        self._commit_undo()
        self.refresh_selection()
        self.status.set(f"{self.target_label}から全 {removed} 件を除外しました．Ctrl+Z で元に戻せます．")

    # --- saving ----------------------------------------------------------
    def confirm_values(self, candidates) -> bool | str:
        suggestion = self.active_suggestion()
        expected = {key: name for a, name in suggestion.groups for key in proposal_keys((a,))}
        mismatch = sum(self.store.is_selected(k) and self.store.group_for(k) != group
                       for k, group in expected.items())
        issues = self.store.warnings()
        if not self.ignore_proposed_masks:
            if any(not self.store.is_masked(k) and self.store.get(*k).value_type in ("string", "number")
                   for area, *_ in suggestion.mask_rules for k in self.store.selected_keys_in(area)):
                issues.append("仮名化条件の提案範囲に元の値が残っています．条件と共有内容を確認してください．")
            if mismatch:
                issues.append(f"提案された仮名化と異なるセルが {mismatch} 件あります．真偽値・空欄は仮名化できません．")
        issues.extend(proposal_issues(self.store, suggestion.ranges, self._sheet_bounds()))
        proposed = proposal_keys(suggestion.ranges)
        inside = sum(map(self.store.is_selected, proposed))
        comparison = f"提案内 {inside}/{len(proposed)} 件，提案外 {len(candidates) - inside} 件" if proposed else ""
        groups = dict(self.store.selected_keys())
        if issues and not messagebox.askokcancel("共有前の確認" if self.share else "保存前の確認", "\n".join(issues) + "\n確認画面に進みますか？", parent=self.root):
            return False
        suggested = self.suggestion.save_as
        dest_hint = f"shared/{suggested.name}" if (self.share and suggested) else ("shared/自動採番" if self.share else "")
        return ConfirmDialog(
            self.root, candidates, sum(bool(g) for g in groups.values()),
            groups=groups, share=self.share,
            project_name=self.project.name if self.project else "",
            spreadsheet_id=self.store.spreadsheet_id or "",
            book_title=self.book_title,
            destination_hint=dest_hint, comparison=comparison,
            sheet_labels=getattr(self, "_preview_labels", None),
            mask_sheet_names=bool(self.share and getattr(self, "mask_sheet_names", False)),
        ).show()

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
            defaultextension=".json", confirmoverwrite=False,
            filetypes=[("JSON", "*.json")],
        )

    def save(self) -> None:
        if getattr(self, "_batch_job", None) or getattr(self, "_selection_job", None) or self._search_pending():
            self.status.set("追加が完了するか，読み込みを中止してから確認してください．")
            return
        if extract_spreadsheet_id(self.id_text.get()) != self.store.spreadsheet_id:
            self.status.set("入力したIDが表示中のシートと一致しません．保存するシートのURLかIDを入力してください．")
            return
        if self.store.spreadsheet_id is None or not self.store.count:
            self.status.set(f"{self.target_label}にセルを追加してください．")
            return
        pseudonyms = getattr(self, "pseudonyms", None)
        if self.store.masked_count and pseudonyms is None and getattr(self, "pseudonyms_factory", None):
            pseudonyms = self.pseudonyms = self.pseudonyms_factory()
        self.store.pseudonyms = pseudonyms
        spreadsheet_id = self.store.spreadsheet_id
        selected_keys = self.store.selected_keys()
        candidates = tuple(self.store.selected_candidates())
        sheet_labels = None
        if self.share and getattr(self, "mask_sheet_names", False):
            if getattr(self, "pseudonyms", None) is None and getattr(self, "pseudonyms_factory", None) is not None:
                self.pseudonyms = self.pseudonyms_factory()
            if getattr(self, "pseudonyms", None) is None:
                self.status.set("限定開示に必要な仮名設定を読み込めないため，共有を中止しました．")
                return
            self.pseudonyms.remember(spreadsheet_id, {
                "sheets": [{"name": s.title, "sheet_id": s.id} for s in self.sheets if s.id >= 0],
                "named_ranges": [],
            })
            sheet_labels = {s.title: self.pseudonyms.sheet(spreadsheet_id, s.title) for s in self.sheets}
        self._preview_labels = sheet_labels
        payload = approved_payload(
            spreadsheet_id,
            candidates,
            sheet_ids=self.store._sheet_ids or None,
            observed_from=self.store.observed_from,
            observed_to=self.store.observed_to,
            masked_info=self.store.masked_metadata(),
            sheet_labels=sheet_labels,
        )
        action = self.confirm_values(candidates)
        if not action:
            return
        if self.store.spreadsheet_id != spreadsheet_id or extract_spreadsheet_id(self.id_text.get()) != spreadsheet_id:
            self.status.set("確認中に対象が変わりました．保存せず中止しました．")
            return
        if self.share:
            if action == "share":
                self.confirm_release(payload, selected_keys=selected_keys)
            elif action == "private":
                try:
                    saved = cell_exports.save_private(payload)
                except (OSError, ValueError):
                    messagebox.showerror("保存できません", "個人用フォルダの権限と空き容量を確認してください．", parent=self.root)
                    return
                self._record_save(spreadsheet_id, selected_keys)
                feedback = getattr(self, "review_feedback", None)
                if feedback and not feedback.discard():
                    return  # Saved; the person keeps the window to send the typed message another way.
                messagebox.showinfo("保存のみ", f"AIには共有していません．個人用の保存先\n{saved}", parent=self.root)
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
                        raise ValueError(f"案件「{root.name}」のファイルは次のフォルダに保存してください．\n{destination.parent}")
                write_payload(destination, payload)
                break
            except ValueError as exc:
                message = f"{exc}\n保存先を選び直しますか？"
            except FileExistsError:
                message = "同名のファイルがあります．別の名前で保存しますか？"
            except OSError:
                message = "保存できませんでした．フォルダの場所，空き容量，書き込み権限を確認して，もう一度試しますか？"
            self.status.set("保存できませんでした．選択は残っています．")
            if not messagebox.askokcancel("保存できませんでした", message, parent=self.root):
                return
        self._record_save(spreadsheet_id, selected_keys)
        saved = Path(destination)
        self.status.set(f"{len(candidates)} 件を保存しました　{saved.name}")
        CommandDialog(self.root, saved, len(payload["cells"]), follow_up_command(spreadsheet_id, saved, self.project))

    def _record_save(self, spreadsheet_id, selected_keys):
        self.saved_keys = selected_keys
        self.saves.append((spreadsheet_id, frozenset(key for key, _ in selected_keys)))

    def choose_denials(self):
        if self._batch_job or getattr(self, "_selection_job", None) \
                or self.store.spreadsheet_id != self.suggestion.spreadsheet_id:
            self.status.set("読み込みや処理が終わってから，却下するセルを指定してください．")
            return
        keys = denial_candidates(self.store, self.active_suggestion().ranges, self._sheet_bounds())
        if not keys:
            self.status.set("却下できる提案セルはありません．共有対象から外してから指定してください．")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("却下する提案セル")
        dialog.transient(self.root)
        ttk.Label(dialog, wraplength=520, text=(
            "選んだセルは「却下」として，値ではなく位置だけをAIに伝えます．"
            "AIは同じ目的でこれらのセルを求め直しません．許可設定は変わりません．\n"
            "見送ったセルは，AIには位置だけが伝わり，"
            "必要なら改めて依頼されることがあります．")).pack(padx=12, pady=8)
        box = tk.Listbox(dialog, selectmode="multiple", exportselection=False, height=14)
        ui.scroll_when_needed(box)
        box.pack(fill="both", expand=True, padx=12)
        pending = getattr(self, "pending_denials", set())
        for i, key in enumerate(keys):
            box.insert("end", f"{cell(*key[1:])}  {key[0]}")
            if key in pending:
                box.selection_set(i)

        def accept():
            chosen = {keys[i] for i in box.curselection()}
            if not self.store.count and chosen:
                if not self.confirm_denials(chosen) or not self.commit_feedback():
                    return
                self.confirmed_denials = chosen
                self._cancel_timers()
                self.root.destroy()
                return
            self.pending_denials = chosen
            self.status.set(f"却下候補 {len(chosen)} 件．AIへの共有確定時に再確認します．")
            dialog.destroy()

        row = ttk.Frame(dialog)
        row.pack(fill="x", padx=12, pady=8)
        ttk.Button(row, text="全選択", command=lambda: box.selection_set(0, "end")).pack(side="left")
        ttk.Button(row, text="全解除", command=lambda: box.selection_clear(0, "end")).pack(side="left")
        ttk.Button(row, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(row, text="指定" if self.store.count else "却下だけ通知…", command=accept).pack(side="right")
        dialog.grab_set()
        box.focus_set()

    def confirm_denials(self, keys):
        return messagebox.askyesno("却下の通知", f"指定した提案セル {len(keys)} 件の却下をAIに通知しますか？\n"
                                   "位置だけが伝わり，AIは同じ目的でこれらのセルを求め直しません．",
                                   parent=self.root, default="no")

    def confirm_release(self, payload: dict, *, selected_keys=None) -> None:
        cells = payload.get("cells") if isinstance(payload, dict) else None
        if (not isinstance(cells, list) or not cells or
                any(not isinstance(item, dict) or item.get("value_type") not in ("string", "number", "boolean", "blank")
                    or (item.get("value_type") == "blank" and (item.get("source") != "blank"
                        or item.get("value", False) is not None or item.get("display_value") != ""))
                    for item in cells)):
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
                parent=self.root, default="no",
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
            key for key in getattr(self, "pending_denials", set())
            if key[0] in bounds and 1 <= key[1] <= bounds[key[0]][0] and 1 <= key[2] <= bounds[key[0]][1]
        } - selected_coords
        if denied and not self.confirm_denials(denied):
            return
        if not self.commit_feedback():
            return
        self.confirmed_denials = denied
        self.release = payload, name
        self._cancel_timers()
        self.root.destroy()

    def _screen_destroyed(self) -> None:
        self._screen_closing = True
        self.cancel_batch_load(quiet=True)

    def _cancel_timers(self) -> None:
        self.cancel_batch_load(quiet=True)
        if self.view_timer is not None:
            self.root.after_cancel(self.view_timer)
            self.view_timer = None
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
            self.submit_timer = None

    def commit_feedback(self) -> bool:
        feedback = getattr(self, "review_feedback", None)
        return feedback is None or feedback.commit()

    def on_close(self, *, explicit=False) -> None:
        if self.share and self.store.count and getattr(self, "load_failure_reason", None) is None:
            discard = f"選択中の {self.store.count} 件は破棄されます．\n"
            denial = ("一部のセルだけを断る場合は，閉じずに「却下」を使います．"
                      if self.suggestion.ranges else "")
            if not messagebox.askokcancel(
                "今回は見送る",
                "AIには見送りと提案セルの位置が伝わります．許可設定は変わりません．\n" + discard + denial,
                parent=self.root, default="cancel",
            ):
                return
        elif self.store.count and self.store.selected_keys() != self.saved_keys and not messagebox.askokcancel(
            "閉じる前の確認", f"選択内容に未保存の変更があります（現在 {self.store.count} 件）．保存せずに閉じますか？", parent=self.root,
        ):
            return
        feedback = getattr(self, "review_feedback", None)
        if feedback and not (feedback.commit() if explicit else feedback.discard()):
            return
        self.unsaved_at_close = len(self.store.selected_keys() - self.saved_keys)
        self._cancel_timers()
        self.root.destroy()


def outcome_report(suggestion: Suggestion, saves: list, unsaved: int) -> str:
    """What became of the AI's suggestion, for the AI: counts only, no cell values or paths."""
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
        lines.append("- 手動保存したファイルは自分で確認する．AIからの依頼では共有を別途確定する")
    return "\n".join(lines)


def main(argv=None, prog=None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = build_parser(prog)
    suggestion = suggestion_from_args(parser, parser.parse_args(argv))
    root = tk.Tk()
    # A project keeps one label per typed value across saves; without one, labels are per file.
    factory = (lambda: cell_exports.project_pseudonyms(suggestion.project)) if suggestion.project else None
    app = CellReview(root, suggestion=suggestion, pseudonyms_factory=factory)
    root.mainloop()
    if suggestion != Suggestion():
        print(outcome_report(suggestion, app.saves, app.unsaved_at_close))


if __name__ == "__main__":
    main()
