"""Human-reviewed selection of values from Google Sheets.

A desktop screen on which a person looks at sheet cells and chooses which
values may be handed to an AI. Supports automatic loading of known targets,
A1 range input (single, rectangular, rows, columns, multi-range), full sheet /
row / column selection with asynchronous batch loading, one-shortcut adoption of
AI proposals, undo/redo, right-click actions, and a searchable final confirmation.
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
from dataclasses import dataclass, field, replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from spsheet_core import extract_id, google, projects, review_style as ui
from . import cell_exports, structure
from .cell_grid import GridView, MASKED_FG
from .cell_selection import (
    DEFAULT_GROUP, MAX_FETCH_CELLS, TILE_COLS, TILE_ROWS,
    Candidate, CellRange, SheetInfo, SelectionStore, approved_payload, cell,
    column_label, column_number, parse_range, parse_user_ranges, split_cell,
)

DETAIL_HINT = "✓ 元の値で保存　　〈仮名〉仮名で保存　　クリック・ドラッグ・Shift拡張・右クリック・Ctrl+A 全選択・Ctrl+Z 戻す"

PREFETCH_ROWS = 20  # rows read beyond the window, so scrolling rarely shows an unread cell
LARGE_LOAD_CONFIRM = 12_000  # ask before fetching more than this many unread cells in one bulk action
MAX_UNDO = 50
MAX_UNDO_ENTRIES = 50_000  # cap total stored delta entries across the undo stack
FIELDS = (
    "sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values("
    "userEnteredValue(stringValue,numberValue,boolValue,formulaValue),"
    "effectiveValue(stringValue,numberValue,boolValue,errorValue(type)),formattedValue))))"
)
SHEET_FIELDS = "properties(title),sheets(properties(sheetId,title,hidden,sheetType,gridProperties(rowCount,columnCount)))"
TYPE_LABELS = {"string": "文字列", "number": "数値", "boolean": "真偽値"}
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
            if type_name == "number" and not math.isfinite(item):
                return "unsupported", None
            return type_name, item
    return "blank", None


def candidates_from_response(response: dict, requested: CellRange, expected_gid: int | None = None) -> list[Candidate]:
    candidates = []
    matched = False
    for sheet in response.get("sheets", []):
        properties = sheet.get("properties", {})
        title = properties.get("title")
        if title != requested.sheet:
            continue
        if expected_gid is not None and properties.get("sheetId") != expected_gid:
            continue
        matched = True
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
    if expected_gid is not None and not matched:
        raise ValueError("取得対象のタブが変わりました．許可範囲とタブを確認してください．")
    return candidates


def fetch_candidates(client, spreadsheet_id: str, requested: CellRange, *, expected_gid: int | None = None) -> list[Candidate]:
    response = client.http_client.fetch_sheet_metadata(
        spreadsheet_id,
        params={"ranges": requested.a1, "includeGridData": True, "fields": FIELDS},
    )
    return candidates_from_response(response, requested, expected_gid)


def _sheets_from_response(response: dict) -> list[SheetInfo]:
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
            id=int(props.get("sheetId", -1)),
        ))
    return sheets


def fetch_sheets(client, spreadsheet_id: str) -> list[SheetInfo]:
    """List sheets in tab order, with the grid size used to pick a first view."""
    response = client.http_client.fetch_sheet_metadata(spreadsheet_id, params={"fields": SHEET_FIELDS})
    return _sheets_from_response(response)


def fetch_book_sheets(client, spreadsheet_id: str) -> tuple[str, list[SheetInfo]]:
    """Fetch spreadsheet title and sheet list in one lightweight metadata call."""
    response = client.http_client.fetch_sheet_metadata(spreadsheet_id, params={"fields": SHEET_FIELDS})
    title = response.get("properties", {}).get("title", "")
    if not isinstance(title, str):
        title = ""
    return title, _sheets_from_response(response)


def extract_spreadsheet_id(text: str) -> str | None:
    """Accept a bare spreadsheet ID or a spreadsheet URL."""
    return extract_id(text.strip())


MAX_SUGGESTIONS = 12
MAX_REASON = 600
SAFE_SAVE_AS = re.compile(r"[\w .\-/\\:~]+")


@dataclass(frozen=True)
class Suggestion:
    """What the AI proposes on the command line. It only pre-fills the screen: the person selects and confirms."""

    spreadsheet_id: str | None = None
    ranges: tuple[CellRange, ...] = ()
    reason: str = ""
    save_as: Path | None = None
    purpose: str = ""
    notes: tuple[tuple[CellRange, str], ...] = ()
    groups: tuple[tuple[CellRange, str], ...] = ()
    project: Path | None = field(default=None, compare=False)

    def description(self) -> str:
        lines = []
        if self.purpose:
            lines.append(f"目的　{self.purpose}")
        if self.reason:
            lines.append(f"理由　{self.reason}")
        for area, note in self.notes:
            lines.append(f"{area.a1}　{note}")
        for group in dict.fromkeys(name for _, name in self.groups):
            areas = " ↔ ".join(area.a1 for area, name in self.groups if name == group)
            lines.append(f"仮名化の提案　{group}　{areas}")
        return "\n".join(lines)


def group_name(text: str) -> str:
    name = " ".join(text.split())
    if not 1 <= len(name) <= 40:
        raise ValueError("グループ名は1〜40文字で入力してください")
    return name


def build_parser(prog=None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="共有するセルを画面で選んで保存します．IDを指定すると起動時にシートを読み込みます．",
    )
    projects.add_project_option(parser)
    parser.add_argument("--id", dest="spreadsheet_id", metavar="ID_OR_URL",
                        help="スプレッドシートのIDまたはURL")
    parser.add_argument("--suggest", action="append", default=[], metavar="RANGE",
                        help="確認を提案する範囲　例 \"'Sheet1'!A1:D1\" （複数可）")
    parser.add_argument("--purpose", default="", help="調査の目的（100文字まで）")
    parser.add_argument("--range-note", nargs=2, action="append", default=[], metavar=("RANGE", "TEXT"),
                        help="提案した範囲ごとの用途（200文字まで）")
    parser.add_argument("--mask-group", nargs=2, action="append", default=[], metavar=("NAME", "RANGE"),
                        help="同じ仮名を使うグループ名と提案内の範囲（複数可）")
    parser.add_argument("--reason", default="", help=f"範囲を確認する理由（{MAX_REASON}文字まで）")
    parser.add_argument("--save-as", metavar="PATH",
                        help="保存先の候補（保存時に変更可能）")
    return parser


def suggestion_from_args(parser: argparse.ArgumentParser, args: argparse.Namespace, *, share=False) -> Suggestion:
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
    if args.save_as and not args.project and not SAFE_SAVE_AS.fullmatch(args.save_as):
        parser.error("--save-as: 使える文字は，文字・数字・空白と . - _ / \\ : ~ です")
    purpose = " ".join(args.purpose.split())
    if len(purpose) > 100:
        parser.error("--purpose は100文字までです")
    notes, groups = {}, []
    assigned = {}
    try:
        for text, note in args.range_note:
            area = parse_range(text)
            note = " ".join(note.split())
            if area not in ranges or area in notes or not 1 <= len(note) <= 200:
                parser.error("--range-note は --suggest と同じ範囲に1件，1〜200文字で指定してください")
            notes[area] = note
        for name, text in args.mask_group:
            area, name = parse_range(text), group_name(name)
            if not any(r.contains((area.sheet, area.first_row, area.first_col))
                       and r.contains((area.sheet, area.last_row, area.last_col)) for r in ranges):
                parser.error("--mask-group は --suggest の範囲内で指定してください")
            for row in range(area.first_row, area.last_row + 1):
                for col in range(area.first_col, area.last_col + 1):
                    key = (area.sheet, row, col)
                    if assigned.setdefault(key, name) != name:
                        parser.error("同じセルに異なる仮名グループは指定できません")
            if (area, name) not in groups:
                groups.append((area, name))
    except ValueError as exc:
        parser.error(str(exc))
    if args.project and args.save_as:
        try:
            args.save_as = (cell_exports.shared_path(args.project, args.save_as) if share
                            else projects.json_path(args.project, "reviewed", args.save_as))
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    return Suggestion(spreadsheet_id, tuple(ranges), reason, Path(args.save_as) if args.save_as else None,
                      purpose, tuple(notes.items()), tuple(groups), args.project)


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


class ThreadWorker:
    """Runs blocking network calls off the UI thread and delivers results on it."""

    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.results: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.timer = self.root.after(40, self._poll)
        self.root.bind("<Destroy>", self._stop, add="+")

    def _stop(self, event):
        if event.widget is self.root:
            self.root.after_cancel(self.timer)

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
                try:
                    done(result, exc)
                except tk.TclError:
                    return
                except Exception:
                    self.root.report_callback_exception(*sys.exc_info())
        except queue.Empty:
            pass
        try:
            if self.root.winfo_exists():
                self.timer = self.root.after(40, self._poll)
        except tk.TclError:
            pass


class ConfirmDialog(tk.Toplevel):
    """Final check: exact values that will be shared or written, with search/filter and sheet summary."""

    def __init__(self, parent, candidates: list[Candidate], masked_count: int = 0, *,
                 originals=None, groups=None, share=False, project_name: str = "",
                 spreadsheet_id: str = "", book_title: str = "", destination_hint: str = ""):
        super().__init__(parent)
        self.title("共有する値の最終確認" if share else "保存する値の最終確認")
        self.transient(parent)
        self.result = False
        self.candidates = candidates
        self.originals = originals or candidates
        self.groups = groups or {}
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
        ttk.Label(frame, text=heading, style="Title.TLabel").pack(anchor="w")

        counts: dict[str, int] = {}
        for c in candidates:
            counts[c.sheet] = counts.get(c.sheet, 0) + 1
        sheet_summary = "，".join(f"{name}: {n}件" for name, n in counts.items())

        info_lines = [
            f"仮名 {masked_count} 件　／　元の値 {len(candidates) - masked_count} 件"
            + (f"　（{sheet_summary}）" if sheet_summary else "")
        ]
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
            info_lines.append("「この内容をAIに共有」で案件の shared/ に保存します．「保存のみ」は個人用フォルダに保存しAIには共有しません．")
        else:
            info_lines.append("シート名・位置・スプレッドシートIDも保存します．")
        ttk.Label(frame, style="Hint.TLabel", text="\n".join(info_lines),
                  wraplength=860, justify="left").pack(anchor="w", pady=(2, 8))

        # Search & filter bar
        filter_bar = ttk.Frame(frame)
        filter_bar.pack(fill="x", pady=(0, 6))
        ttk.Label(filter_bar, text="絞り込み", style="Hint.TLabel").pack(side="left")
        self.filter_text = tk.StringVar(self)
        ttk.Entry(filter_bar, textvariable=self.filter_text, width=26).pack(side="left", padx=(6, 10))
        self.filter_mode = tk.StringVar(self, value="すべて")
        mode_combo = ttk.Combobox(
            filter_bar, textvariable=self.filter_mode, state="readonly", width=12,
            values=("すべて", "元の値のみ", "仮名化のみ"),
        )
        mode_combo.pack(side="left")
        self.shown_label = ttk.Label(filter_bar, style="Hint.TLabel")
        self.shown_label.pack(side="right")

        # Table
        table_frame = ttk.Frame(frame)
        table_frame.pack(side="top", fill="both", expand=True)
        columns = ("sheet", "cell", "type", "original", "group", "value")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (("sheet", "シート", 115), ("cell", "セル", 62), ("type", "元の型", 72),
                                  ("original", "元の値（確認用）", 190), ("group", "仮名グループ", 125),
                                  ("value", "保存する値", 240)):
            self.table.heading(key, text=label, anchor="w")
            self.table.column(key, width=width, minwidth=56, stretch=key == "value")
        ui.scroll_when_needed(self.table)
        ui.scroll_when_needed(self.table, "x")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.tag_configure("masked", foreground=MASKED_FG, background="#f1f8f5")

        self.filter_text.trace_add("write", lambda *_: self._populate())
        mode_combo.bind("<<ComboboxSelected>>", lambda _e: self._populate())
        self.table.bind("<<TreeviewSelect>>", self._show_details)
        self._populate()
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self.bind("<Escape>", lambda _e: self._cancel())
        self.grab_set()

    def _populate(self) -> None:
        query = self.filter_text.get().strip().casefold()
        mode = self.filter_mode.get()
        self.table.delete(*self.table.get_children())
        shown = 0
        for index, candidate in enumerate(self.candidates):
            original = self.originals[index]
            group = self.groups.get(SelectionStore.key(candidate))
            if mode == "元の値のみ" and group:
                continue
            if mode == "仮名化のみ" and not group:
                continue
            orig_str = stored_text(original)
            val_str = stored_text(candidate)
            if query:
                haystack = f"{candidate.sheet} {candidate.cell} {orig_str} {val_str} {group or ''}".casefold()
                if query not in haystack:
                    continue
            self.table.insert(
                "", "end", iid=str(index),
                tags=("masked",) if group else (),
                values=(
                    candidate.sheet, candidate.cell, TYPE_LABELS[original.value_type],
                    one_line(orig_str, 100), group or "元のまま", one_line(val_str, 200),
                ),
            )
            shown += 1
        self.shown_label.configure(text=f"表示 {shown} / {len(self.candidates)} 件")
        children = self.table.get_children()
        if children:
            self.table.selection_set(children[0])
            self.table.focus(children[0])
            self._show_details()
        else:
            self._show_details()

    def _show_details(self, _event=None) -> None:
        selected = self.table.selection()
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        if selected:
            index = int(selected[0])
            original, saved = self.originals[index], self.candidates[index]
            self.details.insert("1.0", f"{saved.sheet}!{saved.cell}　{SOURCE_LABELS[original.source]}\n"
                                f"画面の表示　{original.display_value}\n元の値　{stored_text(original)}\n保存する値　{stored_text(saved)}")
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
        self.more = ttk.Button(frame, text="＋  自分で構造と統合する場合", style="Plain.TButton",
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
            self.more.configure(text="＋  自分で構造と統合する場合")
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
            self.feedback.configure(text="コピーできませんでした．文字を選択してコピーしてください")
            return
        self.feedback.configure(text="コピーしました")


class CellReview:
    fetch_delay = 120  # ms to wait after the last scroll before reading the cells now in view

    def __init__(self, root: tk.Tk | tk.Toplevel, client_factory=None, worker=None, suggestion: Suggestion | None = None,
                 share: bool = False, on_title=None):
        self.root = root
        self.suggestion = suggestion or Suggestion()
        self.on_title = on_title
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
        self.saved_keys: frozenset = frozenset()
        self.saves: list[tuple[str, frozenset]] = []
        self.share = share
        self.release: tuple[dict, str | None] | None = None
        self.unsaved_at_close = 0
        self._badges: tuple = ()
        self._undo_stack: list = []
        self._redo_stack: list = []
        self._batch_job: dict | None = None
        self._batch_token = 0
        self._prefetch_queue: list[CellRange] = []

        self.id_text = tk.StringVar()
        self.range_text = tk.StringVar()
        self.status = tk.StringVar(value="共有するセルは自分で選びます．確定するまでAIに共有されません．")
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
        self.project = self.suggestion.project
        root.title("スプレッドシートのセル確認" + (f"  |  {self.project.name}" if self.project else ""))
        ui.configure(root)
        ui.fit_window(root, 1280, 820, min_width=640, min_height=480)
        outer = ttk.Frame(root, padding=(16, 10))
        outer.pack(fill="both", expand=True)

        step_labels = ("セルを選択", "共有内容を確認", "完了") if self.share else ("セルを選択", "保存内容を確認", "結果")
        ui.steps(outer, 1, labels=step_labels)

        # Source bar
        self.source = ttk.Frame(outer)
        self.source.pack(fill="x", pady=(0, 8))
        if self.project:
            ttk.Label(self.source, text=f"案件　{self.project.name}", style="Strong.TLabel",
                      wraplength=220).pack(side="left", padx=(0, 12))
        self.source_label = ttk.Label(self.source, text="URL または ID", style="Strong.TLabel")
        self.source_label.pack(side="left", padx=(0, 8))
        self.book_title_label = ttk.Label(self.source, text="", style="Strong.TLabel")
        self.id_entry = ttk.Entry(self.source, textvariable=self.id_text)
        self.id_entry.pack(side="left", fill="x", expand=True)
        self.source_button = ttk.Button(self.source, text="開く", style="Primary.TButton", command=self.on_id_submit)
        self.source_button.pack(side="right", padx=(8, 0))

        # Pack footer and notices first so a short window can never squeeze them out.
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(6, 0))
        ui.divider(outer, side="bottom", pady=(5, 0))
        confirm_label = "共有内容を確認 (Ctrl+Enter)" if self.share else "保存内容を確認 (Ctrl+Enter)"
        self.save_button = ttk.Button(footer, text=confirm_label, style="Primary.TButton",
                                      command=self.save, state="disabled")
        self.save_button.pack(side="right")
        ttk.Button(footer, text="すべて解除", style="Plain.TButton", command=self.clear_all).pack(side="right", padx=(0, 6))
        ttk.Button(footer, text="ショートカット (F1)", style="Plain.TButton",
                   command=self.show_shortcuts).pack(side="right", padx=(0, 6))
        ttk.Label(footer, textvariable=self.count_text, style="Strong.TLabel").pack(side="left")

        notices = ttk.Frame(outer)
        notices.pack(side="bottom", fill="x")
        self.cancel_load_button = ttk.Button(notices, text="読み込み中止", style="Danger.TButton",
                                             command=self.cancel_batch_load)
        self.retry_button = ttk.Button(notices, text="再試行", command=self.retry, state="disabled")
        self.notice_label = status = ttk.Label(notices, textvariable=self.status, style="Status.TLabel", wraplength=500)
        status.pack(side="left", fill="x", expand=True)
        notices.bind("<Configure>", lambda e: status.configure(wraplength=max(180, e.width - 140)))

        # AI proposal panel
        self._build_suggestions(outer)

        # Main body: sheet list (left) + selection/masking toolbars & grid (right)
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

        # Row 1: Range input (move / select / deselect) + sheet-wide & undo actions
        sel_bar = ttk.Frame(right)
        sel_bar.pack(fill="x", pady=(0, 5))
        ttk.Label(sel_bar, text="範囲 (A1)", style="Strong.TLabel").pack(side="left")
        self.range_entry = ttk.Entry(sel_bar, textvariable=self.range_text, width=16)
        self.range_entry.pack(side="left", padx=(6, 4))
        self.range_entry.bind("<Return>", lambda _e: self.on_range_submit())
        self.range_entry.bind("<Shift-Return>", lambda _e: self.select_range_input())
        self.range_entry.bind("<FocusIn>", lambda _e: self.range_entry.selection_range(0, "end"))
        ttk.Button(sel_bar, text="選択", style="Soft.TButton", command=self.select_range_input).pack(side="left", padx=2)
        ttk.Button(sel_bar, text="解除", command=lambda: self.select_range_input(select=False)).pack(side="left", padx=2)
        ttk.Button(sel_bar, text="移動", style="Plain.TButton", command=self.goto_range_input).pack(side="left", padx=(2, 6))

        ttk.Button(sel_bar, text="シート全体", command=self.toggle_current_sheet).pack(side="left", padx=2)
        ttk.Button(sel_bar, text="シート解除", style="Plain.TButton", command=self.clear_current_sheet).pack(side="left", padx=2)

        self.redo_button = ttk.Button(sel_bar, text="やり直し", style="Plain.TButton", command=self.redo, state="disabled")
        self.redo_button.pack(side="right", padx=(2, 0))
        self.undo_button = ttk.Button(sel_bar, text="戻す", style="Plain.TButton", command=self.undo, state="disabled")
        self.undo_button.pack(side="right", padx=2)

        # Row 2: Masking bar
        mode = ttk.Frame(right)
        mode.pack(fill="x", pady=(0, 6))
        ttk.Label(mode, text="仮名化対象", style="Strong.TLabel").pack(side="left")
        self.scope = ttk.Combobox(mode, width=12, values=("現在の列", "現在の行", "直前の範囲", "このシート", "全シート"))
        self.scope.current(0)
        self.scope.pack(side="left", padx=(6, 6))
        ttk.Label(mode, text="グループ").pack(side="left")
        self.group = ttk.Combobox(mode, width=12, values=(DEFAULT_GROUP,))
        self.group.set(DEFAULT_GROUP)
        self.group.pack(side="left", padx=(6, 6))
        ttk.Button(mode, text="仮名化", style="Soft.TButton", command=self.change_mask).pack(side="left", padx=2)
        ttk.Button(mode, text="仮名解除", command=lambda: self.change_mask(clear=True)).pack(side="left", padx=2)
        ttk.Label(mode, text="例: A1:D20, B:D, 1:5",
                  style="Hint.TLabel").pack(side="right")

        detail = ttk.Label(right, textvariable=self.detail_text, style="Status.TLabel", justify="left")
        detail.pack(side="bottom", fill="x", pady=(5, 0))
        right.bind("<Configure>", lambda e: detail.configure(wraplength=max(240, e.width - 12)))

        self.grid = GridView(
            right, self.store.get, self.store.is_loaded, self.store.is_selected, self.store.group_for,
            self.on_toggle, self.on_restore, self.on_focus_cell, self.on_view, self.status.set,
            on_select_sheet=self.toggle_current_sheet,
            on_select_column=self.toggle_columns,
            on_select_row=self.toggle_rows,
            on_before_change=self._begin_undo,
            on_after_change=self._commit_undo,
            on_context_menu=self._show_context_menu,
        )
        self.grid.on_header = self.scope.set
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
        root.bind("<Control-Shift-A>", self._on_approve_shortcut)
        root.bind("<Control-Shift-a>", self._on_approve_shortcut)
        root.bind("<Alt-a>", self._on_approve_shortcut)
        root.bind("<Alt-A>", self._on_approve_shortcut)
        root.bind("<Control-Return>", self._on_confirm_shortcut)
        root.bind("<F1>", lambda _e: self.show_shortcuts() or "break")
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        if self.suggestion.spreadsheet_id:
            self.id_text.set(self.suggestion.spreadsheet_id)
            if self.share:
                self.id_entry.configure(state="readonly")
                self.source_label.configure(text="対象ID")
                self.source_button.configure(text="対象固定", state="disabled", style="Plain.TButton")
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
        if self.active_suggestion().ranges:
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
            return self.suggestion
        return Suggestion()

    def cancel_source(self, _event=None):
        if self.store.spreadsheet_id:
            self.id_text.set(self.store.spreadsheet_id)
            self.on_id_submit()

    def show_source(self):
        self.source_label.configure(text="スプレッドシート", style="Hint.TLabel")
        if self.book_title:
            self.book_title_label.configure(text=f"「{self.book_title}」")
            if not self.book_title_label.winfo_manager():
                self.book_title_label.pack(side="left", before=self.id_entry, padx=(0, 8))
        elif self.book_title_label.winfo_manager():
            self.book_title_label.pack_forget()
        self.id_entry.configure(state="readonly", style="Loaded.TEntry")
        if self.share:
            self.source_button.configure(text="対象固定", state="disabled", style="Plain.TButton")
        else:
            self.source_button.configure(text="切り替え", command=self.edit_source, style="Plain.TButton")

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
        self.refresh_suggestions()

    def refresh_suggestions(self) -> None:
        for child in self.proposal.winfo_children():
            child.destroy()
        s = self.active_suggestion()
        if s != self.suggestion and self.store.spreadsheet_id:
            ttk.Label(self.proposal, text="シートを切り替えたため，元のシート用の提案範囲と保存名は使いません．",
                      style="Hint.TLabel").pack(anchor="w", pady=(0, 4))
        if not s.ranges and not s.description():
            return

        card = ttk.Frame(self.proposal, style="Card.TFrame", padding=(10, 7))
        card.pack(fill="x", pady=(0, 8))

        if s.ranges:
            row = ttk.Frame(card, style="CardRow.TFrame")
            row.pack(fill="x")
            ttk.Label(row, text="AI の提案（青枠）", style="Proposal.TLabel",
                      background=ui.SUBTLE).pack(side="left", padx=(0, 8))
            choices = ttk.Combobox(row, state="readonly", values=[r.a1 for r in s.ranges])
            self.range_choices = choices
            choices.current(0)

            def go(_event=None):
                if choices.current() >= 0:
                    self.show_suggested(s.ranges[choices.current()])

            def select_one():
                if choices.current() >= 0:
                    self.select_suggested_range(s.ranges[choices.current()])

            adopt_label = (
                "提案どおり選択・仮名化 (Ctrl+Shift+A)" if s.groups
                else "全提案を選択 (Ctrl+Shift+A)"
            )
            ttk.Button(row, text=adopt_label, style="Primary.TButton",
                       command=self.approve_suggestion).pack(side="right")
            if s.groups:
                ttk.Button(row, text="提案どおりに仮名化…", style="Soft.TButton",
                           command=lambda: self.change_mask(proposed=True)).pack(side="right", padx=(0, 4))
            ttk.Button(row, text="この範囲を選択", style="Soft.TButton", command=select_one).pack(side="right", padx=(0, 4))
            ttk.Button(row, text="移動", command=go).pack(side="right", padx=(0, 4))
            choices.pack(side="left", fill="x", expand=True, padx=(0, 6))
            choices.bind("<<ComboboxSelected>>", go)

        description = s.description()
        if description:
            desc_wrap = ttk.Frame(card, style="CardRow.TFrame")
            desc_wrap.pack(fill="x", pady=(5, 0))
            box = tk.Text(desc_wrap, font="TkDefaultFont", height=min(3, description.count("\n") + 1),
                          wrap="char", padx=6, pady=3, borderwidth=0, relief="flat", bg=ui.SUBTLE, fg=ui.INK)
            ui.scroll_when_needed(box)
            box.insert("1.0", description)
            box.configure(state="disabled")
            box.pack(fill="x", expand=True)

    def update_proposal_counts(self):
        ranges = self.active_suggestion().ranges
        if not ranges or not hasattr(self, "range_choices"):
            return
        keys = [key for key, _ in self.store.selected_keys()]
        index = self.range_choices.current()
        self.range_choices.configure(values=[
            f"{area.a1}　選択 {sum(area.contains(k) for k in keys)}/{area.size} 件" for area in ranges
        ])
        self.range_choices.current(max(0, index))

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
            self.scope.current(0)
            self.grid.highlight = requested
            self.grid.focus_pos = (requested.first_row, requested.first_col)
            self.grid.last_range = None
            if requested in self.grid.proposals:
                self.range_choices.current(self.grid.proposals.index(requested))
            self.grid.goto(requested.first_row, requested.first_col)
            self.grid.refresh()

    def select_suggested_range(self, area: CellRange, *, apply_masks: bool = True) -> None:
        """Load if needed and select one AI-proposed range."""
        if not self.sheets:
            self.status.set("先にスプレッドシートを読み込んでください")
            return
        sheet = self._sheet_by_title(area.sheet)
        if sheet is None:
            self.status.set(f"提案されたシート「{area.sheet}」がこのスプレッドシートにありません")
            return
        self.show_suggested(area)

        def finish():
            self._begin_undo()
            keys = self.store.selectable_keys_in(area)
            self.store.set_selected(keys, True)
            self.grid.last_range = area
            masked_n = 0
            if apply_masks:
                groups = [(g_area, name) for g_area, name in self.active_suggestion().groups
                          if g_area.sheet == area.sheet]
                if groups:
                    targets = {k: v for k, v in self.store.mask_targets(groups).items() if area.contains(k)}
                    self.store.apply_groups(targets)
                    masked_n = len(targets)
            self._commit_undo()
            self.refresh_selection()
            msg = f"提案範囲 {area.a1} の {len(keys)} 件を選択しました"
            if masked_n:
                msg += f"（うち仮名化 {masked_n} 件）"
            self.status.set(msg + "．Ctrl+Z で元に戻せます．")

        self._load_ranges_then([area], finish, label=f"提案範囲 {area.a1}")

    def approve_suggestion(self, *, apply_masks: bool = True) -> None:
        """Load and select all AI-proposed ranges (and proposed mask groups if any) in one action."""
        s = self.active_suggestion()
        if not s.ranges:
            self.status.set("AIからの提案範囲はありません")
            return
        if not self.sheets:
            self.status.set("先にスプレッドシートを読み込んでください")
            return
        valid_areas = [a for a in s.ranges if self._sheet_by_title(a.sheet) is not None]
        missing_sheets = [a.sheet for a in s.ranges if self._sheet_by_title(a.sheet) is None]
        if not valid_areas:
            self.status.set("提案されたシートがこのスプレッドシートに見つかりません")
            return

        def finish():
            self._begin_undo()
            total_keys = []
            seen = set()
            for area in valid_areas:
                for k in self.store.selectable_keys_in(area):
                    if k not in seen:
                        seen.add(k)
                        total_keys.append(k)
            self.store.set_selected(total_keys, True)
            masked_n = 0
            if apply_masks and s.groups:
                targets = self.store.mask_targets(s.groups)
                self.store.apply_groups(targets)
                masked_n = len(targets)
            self._commit_undo()
            self.refresh_selection()
            msg = f"AIの提案（{len(valid_areas)} 範囲，{len(total_keys)} 件）を選択しました"
            if masked_n:
                msg += f"（提案どおり仮名化 {masked_n} 件）"
            if missing_sheets:
                msg += f"．見つからないシート: {', '.join(dict.fromkeys(missing_sheets))}"
            self.status.set(msg + "．内容を確認し，Ctrl+Enter で確認画面へ進めます．")

        self._load_ranges_then(valid_areas, finish, label="AIの提案範囲すべて")

    def _open_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
        self.current = sheet
        index = next(i for i, s in enumerate(self.sheets) if s.title == sheet.title)
        if self.sheet_list.curselection() != (index,):
            self.sheet_list.selection_clear(0, "end")
            self.sheet_list.selection_set(index)
            self.sheet_list.see(index)
        self.detail_key = None
        self.detail_text.set(DETAIL_HINT)
        self.scope.current(0)
        self.grid.proposals = self.active_suggestion().ranges
        if not highlight:
            highlight = next((a for a in self.grid.proposals if a.sheet == sheet.title), None)
        if highlight in self.grid.proposals and hasattr(self, "range_choices"):
            self.range_choices.current(self.grid.proposals.index(highlight))
        self.grid.set_sheet(sheet, start, highlight)

    # --- Undo / Redo (delta-based, O(changed) memory & time) -------------
    def _begin_undo(self) -> None:
        if self.store._pending_undo is not None:
            self._commit_undo()
        self.store.begin_change()

    def _push_delta(self, stack: list, delta: dict) -> None:
        stack.append(delta)
        while len(stack) > MAX_UNDO or (len(stack) > 1 and sum(len(d) for d in stack) > MAX_UNDO_ENTRIES):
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

    def undo(self) -> None:
        self._commit_undo()
        if not self._undo_stack:
            return
        inverse = self.store.apply_delta(self._undo_stack.pop())
        if inverse:
            self._push_delta(self._redo_stack, inverse)
        self._sync_undo_buttons()
        self.refresh_selection()
        self.status.set("直前の選択操作を元に戻しました")

    def redo(self) -> None:
        self._commit_undo()
        if not self._redo_stack:
            return
        inverse = self.store.apply_delta(self._redo_stack.pop())
        if inverse:
            self._push_delta(self._undo_stack, inverse)
        self._sync_undo_buttons()
        self.refresh_selection()
        self.status.set("操作をやり直しました")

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
            self._idle("IDまたはURLの形式が正しくありません．URLは /spreadsheets/d/ を含むものを指定してください")
            return
        if spreadsheet_id == self.store.spreadsheet_id and self.sheets:
            self.id_text.set(spreadsheet_id)
            self.show_source()
            self._idle("読み込み済みのスプレッドシートを表示しています")
            return
        if self.store.count and not messagebox.askokcancel(
            "確認", f"別のスプレッドシートを読み込むと，選択中の {self.store.count} 件が破棄されます．続けますか？", parent=self.root,
        ):
            self.id_text.set(self.store.spreadsheet_id)
            self.show_source()
            self._idle("切り替えをキャンセルしました")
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
            self._idle("入力が変更されたため，読み込みを中止しました")
            return
        if exc is not None:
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
        self.store.reset(spreadsheet_id, [sheet.title for sheet in sheets])
        self._undo_stack.clear()
        self._redo_stack.clear()
        self._sync_undo_buttons()
        self.show_source()
        self.failed_box = None
        self.set_retry(False)
        self.refresh_suggestions()
        self.scope.current(0)
        self.group.set(DEFAULT_GROUP)
        self.sheets = sheets
        self.current = None
        self.saved_keys = frozenset()
        self.detail_key = None
        self.detail_text.set(DETAIL_HINT)
        self.grid.show_message("シートを選ぶと，先頭の範囲が表示されます")
        self.refresh_sheet_list(force=True)
        self.refresh_selection()
        first = next((i for i, sheet in enumerate(sheets) if sheet.has_grid and not sheet.hidden),
                     next((i for i, sheet in enumerate(sheets) if sheet.has_grid), None))
        if first is None:
            self._idle("セルを持つシートがありません")
            return
        self._idle(f"シート {len(sheets)} 枚を読み込みました")
        suggested_list = [r for r in self.active_suggestion().ranges
                          if any(s.title == r.sheet and s.has_grid for s in sheets)]
        if suggested_list:
            # Queue remaining proposed ranges for quiet background prefetch once view settles.
            self._prefetch_queue = list(suggested_list[1:])
            first_sug = suggested_list[0]
            if hasattr(self, "range_choices"):
                self.range_choices.current(self.suggestion.ranges.index(first_sug))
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
            self.status.set("このシートにはセルがない（グラフなど）ため，表示できません")
            self.refresh_sheet_list(force=True)
            return
        if self.current is not None and sheet.title == self.current.title:
            return
        self._open_sheet(sheet)

    # --- range input, sheet / column / row selection ---------------------
    def _parse_range_entry(self) -> list[tuple[CellRange, bool]] | None:
        if self.current is None:
            self.status.set("先にシートを選んでください")
            return None
        try:
            return parse_user_ranges(self.range_text.get(), self.current.title, self._sheet_bounds())
        except ValueError as exc:
            self.status.set(str(exc))
            return None

    def _focus_area_start(self, area: CellRange) -> SheetInfo | None:
        sheet = self._sheet_by_title(area.sheet)
        if sheet is None:
            return None
        if self.current is None or self.current.title != sheet.title:
            self._open_sheet(sheet, (area.first_row, area.first_col))
        else:
            self.grid.focus_pos = (area.first_row, area.first_col)
            self.grid.goto(area.first_row, area.first_col)
        return sheet

    def goto_range_input(self) -> None:
        parsed = self._parse_range_entry()
        if not parsed:
            return
        if self._focus_area_start(parsed[0][0]) is None:
            self.status.set(f"シート「{parsed[0][0].sheet}」が見つかりません")
            return
        self.grid.body.focus_set()

    def on_range_submit(self) -> None:
        """Single cell (e.g. D25) moves there; multi-cell range (e.g. A1:D20, B:D) moves and selects."""
        parsed = self._parse_range_entry()
        if not parsed:
            return
        if len(parsed) == 1 and parsed[0][1]:
            self._focus_area_start(parsed[0][0])
            self.grid.body.focus_set()
            return
        self.select_range_input(select=True)

    def select_range_input(self, *, select: bool = True) -> None:
        parsed = self._parse_range_entry()
        if not parsed:
            return
        areas = [area for area, _single in parsed]
        self._focus_area_start(areas[0])

        if not select:
            self._begin_undo()
            keys = [k for area in areas for k in self.store.selectable_keys_in(area)]
            removed = self.store.set_selected(keys, False)
            self._commit_undo()
            self.refresh_selection()
            self.status.set(f"指定範囲の選択を {removed} 件解除しました")
            self.grid.body.focus_set()
            return

        def finish():
            self._begin_undo()
            keys = []
            seen = set()
            for area in areas:
                for k in self.store.selectable_keys_in(area):
                    if k not in seen:
                        seen.add(k)
                        keys.append(k)
            self.store.set_selected(keys, True)
            self._commit_undo()
            self.grid.last_range = areas[-1]
            self.refresh_selection()
            current_title = self.current.title if self.current is not None else None
            label = "，".join(a.cells_a1 if a.sheet == current_title else a.a1 for a in areas)
            self.status.set(f"範囲 {label} の {len(keys)} 件を選択しました．Ctrl+Z で元に戻せます．")
            self.grid.body.focus_set()

        label = "，".join(a.a1 for a in areas[:2]) + (" ほか" if len(areas) > 2 else "")
        self._load_ranges_then(areas, finish, label=f"範囲 {label}")

    def _toggle_area(self, area: CellRange, *, load_label: str, select_msg: str, deselect_msg: str,
                     empty_msg: str | None = None) -> None:
        def finish():
            keys = self.store.selectable_keys_in(area)
            if not keys and empty_msg:
                self.status.set(empty_msg)
                return
            self._begin_undo()
            selecting = not (keys and all(self.store.is_selected(k) for k in keys))
            self.store.set_selected(keys, selecting)
            self._commit_undo()
            self.grid.last_range = area
            self.refresh_selection()
            self.status.set((select_msg if selecting else deselect_msg).format(n=len(keys)))

        self._load_ranges_then([area], finish, label=load_label)

    def toggle_current_sheet(self) -> None:
        """Select all cells in the current sheet (loading unread blocks first), or deselect if all are selected."""
        if self.current is None:
            self.status.set("先にシートを選んでください")
            return
        sheet = self.current
        area = CellRange(sheet.title, 1, 1, self.grid.n_rows, self.grid.n_cols)
        self._toggle_area(
            area,
            load_label=f"シート「{sheet.title}」全体",
            select_msg=f"シート「{sheet.title}」全体の {{n}} 件を選択しました．Ctrl+Z で戻せます．",
            deselect_msg=f"シート「{sheet.title}」全体の選択（{{n}} 件）を解除しました",
            empty_msg=f"シート「{sheet.title}」に選択可能なセルがありません",
        )

    def toggle_columns(self, first_col: int, last_col: int) -> None:
        if self.current is None:
            return
        sheet = self.current
        area = CellRange(sheet.title, 1, first_col, self.grid.n_rows, last_col)
        col_desc = column_label(first_col) if first_col == last_col else f"{column_label(first_col)}:{column_label(last_col)}"
        self._toggle_area(
            area,
            load_label=f"{col_desc} 列全体",
            select_msg=f"{sheet.title} の {col_desc} 列全体（{{n}} 件）を選択しました",
            deselect_msg=f"{sheet.title} の {col_desc} 列全体（{{n}} 件）の選択を解除しました",
        )

    def toggle_rows(self, first_row: int, last_row: int) -> None:
        if self.current is None:
            return
        sheet = self.current
        area = CellRange(sheet.title, first_row, 1, last_row, self.grid.n_cols)
        row_desc = str(first_row) if first_row == last_row else f"{first_row}:{last_row}"
        self._toggle_area(
            area,
            load_label=f"{row_desc} 行全体",
            select_msg=f"{sheet.title} の {row_desc} 行全体（{{n}} 件）を選択しました",
            deselect_msg=f"{sheet.title} の {row_desc} 行全体（{{n}} 件）の選択を解除しました",
        )

    def clear_current_sheet(self) -> None:
        if self.current is None:
            return
        sheet_title = self.current.title
        count = self.store.counts_by_sheet().get(sheet_title, 0)
        if not count:
            self.status.set(f"シート「{sheet_title}」に選択中のセルはありません")
            return
        self._begin_undo()
        self.store.deselect_sheet(sheet_title)
        self._commit_undo()
        self.refresh_selection()
        self.status.set(f"シート「{sheet_title}」の選択 {count} 件を解除しました．Ctrl+Z で戻せます．")

    def _load_ranges_then(self, areas: list[CellRange], on_complete, *, label: str) -> None:
        """Ensure every block overlapping `areas` is loaded, then invoke `on_complete`."""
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
            if not messagebox.askokcancel(
                "広範囲の読み込み確認",
                f"{label} には未読み込みのセルが最大約 {est_cells:,} 件あります．\n"
                "Google Sheets から読み込んで選択しますか？（読み込み中でも中止できます）",
                parent=self.root,
            ):
                self.status.set("読み込みをキャンセルしました")
                return
            if not self.root.winfo_exists() or self.store.spreadsheet_id != spreadsheet_id:
                return
        self._batch_token += 1
        self._batch_job = {
            "token": self._batch_token,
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
        btn = getattr(self, "cancel_load_button", None)
        if btn is None:
            return
        if visible:
            if not btn.winfo_manager():
                btn.pack(side="right", before=self.notice_label, padx=(6, 0))
        else:
            if btn.winfo_manager():
                btn.pack_forget()

    def cancel_batch_load(self, *, quiet: bool = False) -> None:
        had_job = getattr(self, "_batch_job", None) is not None
        self._batch_job = None
        if hasattr(self, "_batch_token"):
            self._batch_token += 1
        self._show_cancel_load(False)
        if had_job and not quiet:
            self._idle("広範囲の読み込みを中止しました（読み込み済みのセルは利用できます）")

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
            if (self._batch_job["spreadsheet_id"] != self.store.spreadsheet_id
                    or self._batch_job.get("token") != getattr(self, "_batch_token", self._batch_job.get("token"))):
                self.cancel_batch_load(quiet=True)
            else:
                box = self._next_batch_box()
                if box is None:
                    job = self._batch_job
                    self._batch_job = None
                    self._show_cancel_load(False)
                    self._idle(f"{job['label']} の読み込みが完了しました")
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
        try:
            typing = self.root.focus_get() is self.range_entry
        except (KeyError, tk.TclError):
            typing = False
        if self.detail_key and not window.contains(self.detail_key):
            self.detail_key = None
            self.detail_text.set(DETAIL_HINT)
        if not typing:
            self.range_text.set(window.cells_a1)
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
            box = self.failed_box
            self.failed_box = None
            self._read_box(self.store.spreadsheet_id, box)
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
        self.refresh_detail()
        self.set_retry(False)
        self._busy(progress or f"{box.sheet} の {box.cells_a1} を読み込み中…")
        sheet = self._sheet_by_title(box.sheet)
        expected_gid = sheet.id if sheet and sheet.id >= 0 else None
        self.worker.submit(
            lambda: fetch_candidates(self._client(), spreadsheet_id, box, expected_gid=expected_gid),
            lambda result, exc: self._box_loaded(spreadsheet_id, box, result, exc),
        )

    def _box_loaded(self, spreadsheet_id: str, box: CellRange, candidates, exc) -> None:
        self.fetching = False
        self.loading_box = None
        if spreadsheet_id != self.store.spreadsheet_id:
            self.cancel_batch_load(quiet=True)
            self._fetch_view()
            return
        if exc is not None:
            self.failed_box = box
            self.cancel_batch_load(quiet=True)
            self.set_retry(True)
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
        self.set_retry(bool(self.failed_box or self.retry_id))
        self.refresh_selection()
        if self._batch_job is not None:
            self._advance_batch_or_view()
            return
        message = f"{box.sheet} のセルを読み込みました"
        if dropped:
            message += f"．シート側で値が変わったため，{dropped} 件の選択を解除しました"
        if self.failed_box:
            message += f"．未取得の範囲 {self.failed_box.a1} は「再試行」で読み込めます"
        self._idle(message)
        self._fetch_view()

    # --- context menu & shortcuts help -----------------------------------
    def _show_context_menu(self, event, row: int, col: int) -> None:
        if self.current is None:
            return
        col_name = column_label(col)
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label=f"セル {col_name}{row} を選択 / 解除", command=self.grid.toggle_focused)
        menu.add_command(label=f"{col_name} 列全体を選択 / 解除", command=lambda: self.toggle_columns(col, col))
        menu.add_command(label=f"{row} 行全体を選択 / 解除", command=lambda: self.toggle_rows(row, row))
        menu.add_separator()
        menu.add_command(label="このシート全体を選択 / 解除 (Ctrl+A)", command=self.toggle_current_sheet)
        menu.add_command(label="このシートの選択を解除", command=self.clear_current_sheet)
        if self.active_suggestion().ranges:
            menu.add_separator()
            menu.add_command(label="AIの提案をすべて選択 (Ctrl+Shift+A)", command=self.approve_suggestion)
        menu.add_separator()
        menu.add_command(label=f"{col_name} 列の選択セルを仮名化", command=lambda: self._quick_mask(col_name))
        menu.add_command(label=f"{row} 行の選択セルを仮名化", command=lambda: self._quick_mask(str(row)))
        menu.add_command(label="選択セルの仮名化を解除", command=lambda: self._quick_mask("このシート", clear=True))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _quick_mask(self, scope_text: str, *, clear: bool = False) -> None:
        self.scope.set(scope_text)
        self.change_mask(clear=clear)

    def show_shortcuts(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("操作とショートカット")
        dialog.transient(self.root)
        ui.fit_window(dialog, 520, 420, min_width=440, min_height=340)
        box = ttk.Frame(dialog, padding=18)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="キーボード・マウス操作一覧", style="Title.TLabel").pack(anchor="w", pady=(0, 10))
        items = (
            ("クリック / ドラッグ", "セル・矩形範囲の選択と解除"),
            ("Shift + クリック / 矢印", "フォーカス位置から矩形範囲を拡張選択"),
            ("Space", "フォーカス中セルの選択を切り替え"),
            ("列 / 行見出しクリック", "列全体・行全体を選択／解除（Shiftで複数列・行）"),
            ("列見出し境界ドラッグ", "列幅を調整（ダブルクリックで既定幅に戻す）"),
            ("左上「全選択」 / Ctrl+A", "現在のシート全体を選択／解除"),
            ("Ctrl+Shift+A / Alt+A", "AIの提案範囲をすべて選択（仮名化提案も適用）"),
            ("範囲入力 + Enter", "単一セルなら移動，範囲（A1:D20 等）なら選択"),
            ("Ctrl+Z / Ctrl+Y", "選択・仮名化操作を元に戻す／やり直す"),
            ("右クリック", "列・行・シート選択や仮名化のメニューを表示"),
            ("Ctrl+Enter", "確認画面へ進む"),
        )
        for key, desc in items:
            row = ttk.Frame(box)
            row.pack(fill="x", pady=2)
            ttk.Label(row, text=key, style="Strong.TLabel", width=24).pack(side="left")
            ttk.Label(row, text=desc, style="Hint.TLabel").pack(side="left", fill="x", expand=True)
        ttk.Button(box, text="閉じる", style="Primary.TButton", command=dialog.destroy).pack(anchor="e", pady=(12, 0))
        dialog.bind("<Escape>", lambda _e: dialog.destroy())
        dialog.grab_set()

    # --- selection & masking ---------------------------------------------
    def on_toggle(self, keys, state: bool) -> None:
        self.store.set_selected(keys, state)
        self.refresh_selection()

    def on_restore(self, items) -> None:
        self.store.restore_many(items)

    def mask_scope(self):
        """Resolve the requested scope without loading any additional cells."""
        scope = self.scope.get().strip().upper()
        if scope == "全シート":
            return None, scope
        if not self.current:
            raise ValueError("シートを選んでください")
        title = self.current.title
        if scope == "このシート":
            return CellRange(title, 1, 1, self.grid.n_rows, self.grid.n_cols), f"{title} 全体"
        if scope == "直前の範囲":
            area = self.grid.last_range
            if not area:
                raise ValueError("先に表で範囲を選んでください")
            return area, area.a1
        if scope in ("現在の列", "現在の行"):
            if not self.grid.focus_pos:
                raise ValueError("表でセルを選んでください")
            row, col = self.grid.focus_pos
            scope = column_label(col) if scope == "現在の列" else str(row)
        if re.fullmatch("[A-Z]{1,3}", scope):
            col = column_number(scope)
            return CellRange(title, 1, col, self.grid.n_rows, col), f"{title} の {scope} 列"
        if re.fullmatch("[1-9][0-9]{0,7}", scope):
            row = int(scope)
            return CellRange(title, row, 1, row, self.grid.n_cols), f"{title} の {row} 行"
        parts = scope.split(":")
        if len(parts) not in (1, 2):
            raise ValueError("列，行，または範囲を指定してください（例 B，2，B2:B8）")
        r1, c1 = split_cell(parts[0])
        r2, c2 = split_cell(parts[-1])
        if r2 < r1 or c2 < c1:
            raise ValueError("範囲は左上から右下の順で指定してください")
        area = CellRange(title, r1, c1, r2, c2)
        return area, area.a1

    def change_mask(self, *, clear=False, proposed=False) -> None:
        if not self.store.count:
            self.status.set("先に共有するセルを選んでください")
            return
        if proposed:
            areas = self.active_suggestion().groups
            names = [f"{a.a1} → {name}（対象 {len(self.store.mask_targets([(a, name)]))} 件）" for a, name in areas]
        else:
            try:
                area, label = self.mask_scope()
                name = None if clear else group_name(self.group.get())
            except ValueError as exc:
                self.status.set(str(exc))
                return
            areas = [(area, name)]
            names = [label if clear else f"{label} → {name}"]
        targets = self.store.mask_targets(areas)
        changed = {k: v for k, v in targets.items() if self.store.group_for(k) != v}
        if not changed:
            self.status.set("変更できるセルがありません．範囲内で選択した文字列・数値とグループを確認してください")
            return
        warnings = self.store.warnings(changed)
        # Only prompt when there are mixed-type warnings or explicit proposed-mask confirmation;
        # regular masking/unmasking applies immediately and is reversible via Ctrl+Z.
        if warnings or proposed:
            action = "元の値に戻します" if clear else "仮名にします"
            text = "\n".join(names + [f"選択済みの {len(changed)} 件を{action}．選択範囲は変わりません．"])
            if not clear:
                text += "\n真偽値と後から選ぶセルは対象外です．"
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
            self.status.set(f"{len(changed)} 件を仮名化しました．確認画面で元の値と仮名を照合できます（Ctrl+Z で戻せます）")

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
                group = self.store.group_for(self.detail_key)
                plan = f"仮名で保存（{group}）" if group else "元の値で保存"
            self.detail_text.set(f"{name} ｜ {plan} ｜ {SOURCE_LABELS[candidate.source]}・{TYPE_LABELS[candidate.value_type]}"
                                 f" ｜ 元の値 {one_line(stored_text(candidate), 60)}")

    def refresh_detail(self) -> None:
        if self.detail_key:
            self.on_focus_cell(*self.detail_key, self.store.get(*self.detail_key))

    def refresh_selection(self) -> None:
        self.update_proposal_counts()
        self.grid.aliases = {}
        if self.store.masked_count:
            for item in self.store.selected_candidates():
                key = self.store.key(item)
                if self.store.is_masked(key):
                    self.grid.aliases[key] = item.value
        groups = [DEFAULT_GROUP] + [name for _, name in self.active_suggestion().groups]
        groups.extend(sorted({name for _, name in self.store.selected_keys() if name}))
        self.group.configure(values=list(dict.fromkeys(groups)))
        self.refresh_detail()
        count = self.store.count
        detail = []
        if count:
            detail.append(f"{self.store.sheet_count} シート")
            if self.store.masked_count:
                detail.append(f"仮名化 {self.store.masked_count}")
            areas = self.active_suggestion().ranges
            if areas:
                outside = sum(not any(a.contains(k) for a in areas) for k, _ in self.store.selected_keys())
                detail.append(f"提案外 {outside}")
        self.count_text.set(f"選択中 {count} 件" + (f"（{'，'.join(detail)}）" if detail else ""))
        self.save_button.configure(state="normal" if count else "disabled")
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
        if not self.store.count:
            return
        self._begin_undo()
        removed = self.store.count
        self.store.clear()
        self._commit_undo()
        self.refresh_selection()
        self.status.set(f"選択中の {removed} 件をすべて解除しました．Ctrl+Z で元に戻せます．")

    # --- saving ----------------------------------------------------------
    def confirm_values(self, candidates: list[Candidate]) -> bool | str:
        expected = self.store.mask_targets(self.active_suggestion().groups)
        mismatch = sum(self.store.group_for(key) != group for key, group in expected.items())
        issues = self.store.warnings()
        if mismatch:
            issues.append(f"提案と仮名化の設定が異なるセルが {mismatch} 件あります．元の値で保存するセルに注意してください．")
        originals = self.store.selected_originals()
        groups = dict(self.store.selected_keys())
        if issues and not messagebox.askokcancel("保存前の確認", "\n".join(issues) + "\n確認画面に進みますか？", parent=self.root):
            return False
        suggested = self.suggestion.save_as
        dest_hint = f"shared/{suggested.name}" if (self.share and suggested) else ("shared/自動採番" if self.share else "")
        return ConfirmDialog(
            self.root, candidates, sum(bool(g) for g in groups.values()),
            originals=originals, groups=groups, share=self.share,
            project_name=self.project.name if self.project else "",
            spreadsheet_id=self.store.spreadsheet_id or "",
            book_title=self.book_title,
            destination_hint=dest_hint,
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
        if extract_spreadsheet_id(self.id_text.get()) != self.store.spreadsheet_id:
            self.status.set("入力したIDが表示中のシートと一致しません．保存するシートのURLかIDを入力してください")
            return
        if self.store.spreadsheet_id is None or not self.store.count:
            self.status.set("保存するセルを選択してください")
            return
        spreadsheet_id = self.store.spreadsheet_id
        selected_keys = self.store.selected_keys()
        candidates = self.store.selected_candidates()
        action = self.confirm_values(candidates)
        if not action:
            return
        payload = approved_payload(spreadsheet_id, candidates, [True] * len(candidates))
        if self.share:
            if action == "share":
                self.confirm_release(payload)
            elif action == "private":
                try:
                    saved = cell_exports.save_private(payload)
                except (OSError, ValueError):
                    messagebox.showerror("保存できません", "個人用フォルダの権限と空き容量を確認してください．", parent=self.root)
                    return
                self.saved_keys = selected_keys
                self.saves.append((spreadsheet_id, frozenset(key for key, _ in selected_keys)))
                messagebox.showinfo("保存のみ", f"AIには共有していません．個人用の保存先\n{saved}", parent=self.root)
                self._cancel_timers()
                self.root.destroy()
            return
        while True:
            try:
                destination = self.choose_destination()
                if not destination:
                    self.status.set("保存を中止しました．選択は残っています")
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
            self.status.set("保存できませんでした．選択は残っています")
            if not messagebox.askokcancel("保存できませんでした", message, parent=self.root):
                return
        self.saved_keys = selected_keys
        self.saves.append((spreadsheet_id, frozenset(key for key, _masked in selected_keys)))
        saved = Path(destination)
        self.status.set(f"{len(candidates)} 件を保存しました　{saved.name}")
        CommandDialog(self.root, saved, len(payload["cells"]), follow_up_command(spreadsheet_id, saved, self.project))

    def confirm_release(self, payload: dict) -> None:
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
        self.release = payload, name
        self._cancel_timers()
        self.root.destroy()

    def _cancel_timers(self) -> None:
        self.cancel_batch_load(quiet=True)
        if self.view_timer is not None:
            self.root.after_cancel(self.view_timer)
            self.view_timer = None
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
            self.submit_timer = None

    def on_close(self) -> None:
        if self.store.count and self.store.selected_keys() != self.saved_keys and not messagebox.askokcancel(
            "確認", f"選択内容に未保存の変更があります（現在 {self.store.count} 件）．保存せずに閉じますか？", parent=self.root,
        ):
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
    app = CellReview(root, suggestion=suggestion)
    root.mainloop()
    if suggestion != Suggestion():
        print(outcome_report(suggestion, app.saves, app.unsaved_at_close))


if __name__ == "__main__":
    main()
