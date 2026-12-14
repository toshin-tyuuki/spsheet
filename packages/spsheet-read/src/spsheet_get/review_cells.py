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
from dataclasses import dataclass, field, replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from spsheet_core import google, projects, review_style as ui
from . import cell_exports, structure
from .cell_grid import GridView, MASKED_FG
from .cell_selection import (
    DEFAULT_GROUP, MAX_CELLS, MAX_COLUMN, MAX_FETCH_CELLS, TILE_ROWS, TILE_COLS,
    Candidate, CellRange, SheetInfo, SelectionStore, approved_payload, cell,
    column_label, column_number, parse_range, split_cell,
)

PREFETCH_ROWS = 20  # rows read beyond the window, so scrolling rarely shows an unread cell
FIELDS = (
    "sheets(properties(sheetId,title),data(startRow,startColumn,rowData(values("
    "userEnteredValue(stringValue,numberValue,boolValue,formulaValue),"
    "effectiveValue(stringValue,numberValue,boolValue,errorValue(type)),formattedValue))))"
)
SHEET_FIELDS = "sheets(properties(sheetId,title,hidden,sheetType,gridProperties(rowCount,columnCount)))"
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
            id=int(props.get("sheetId", -1)),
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
MAX_REASON = 600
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
    purpose: str = ""
    notes: tuple[tuple[CellRange, str], ...] = ()
    groups: tuple[tuple[CellRange, str], ...] = ()
    # The project remains active even when the sheet-specific proposal no longer applies.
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


def write_payload(destination: str | Path, payload: dict) -> None:
    """Write the approved JSON, refusing to overwrite an existing file."""
    with open(destination, "x", encoding="utf-8", newline="\n") as output:
        json.dump(payload, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")


def quoted(path: str | Path) -> str:
    """Single quotes keep $ and backticks literal in both PowerShell and sh; a path with a quote gets double quotes."""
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
                done(result, exc)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self.timer = self.root.after(40, self._poll)
        except tk.TclError:
            pass


class ConfirmDialog(tk.Toplevel):
    """Final check: the exact values that will be written to the JSON handed to the AI."""

    def __init__(self, parent, candidates: list[Candidate], masked_count: int = 0, *, originals=None, groups=None, share=False):
        super().__init__(parent)
        self.title("保存する値の最終確認")
        self.transient(parent)
        self.result = False
        self.candidates = candidates
        self.originals = originals or candidates
        groups = groups or {}
        self.geometry(f"{min(860, self.winfo_screenwidth()-40)}x{min(560, self.winfo_screenheight()-80)}")
        self.minsize(640, 460)

        frame = ttk.Frame(self, padding=(18, 12))
        frame.pack(fill="both", expand=True)
        ui.steps(frame, 2)
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        if share:
            ttk.Button(buttons, text="この内容をAIに共有", command=lambda: self._accept("share")).pack(side="right")
            ttk.Button(buttons, text="保存のみ", command=lambda: self._accept("private")).pack(side="right", padx=6)
            ttk.Label(frame, text="「保存のみ」は個人用フォルダに保存します．AIに共有すると案件の shared/ に保存されます．",
                      wraplength=570, style="Hint.TLabel").pack(anchor="w")
        else:
            ttk.Button(buttons, text="保存先を選ぶ…", style="Primary.TButton", command=self._accept).pack(side="right")
        ttk.Button(buttons, text="戻って選び直す", command=self._cancel).pack(side="right", padx=8)
        ttk.Label(frame, text=f"保存するセル　{len(candidates)} 件", style="Title.TLabel").pack(anchor="w")
        ttk.Label(frame, style="Hint.TLabel", text=f"仮名 {masked_count} 件　／　元の値 {len(candidates)-masked_count} 件"
                  "　　シート名・位置・スプレッドシートIDも保存します．").pack(anchor="w", pady=(2, 12))
        details = ttk.Frame(frame)
        details.pack(side="bottom", fill="x", pady=(8, 0))
        self.details = tk.Text(details, height=4, wrap="char", state="disabled", font="TkDefaultFont",
                               bg=ui.SUBTLE, fg=ui.INK, borderwidth=0, padx=10, pady=7)
        ui.scroll_when_needed(self.details)
        self.details.pack(fill="x")
        table_frame = ttk.Frame(frame)
        table_frame.pack(side="top", fill="both", expand=True)
        columns = ("sheet", "cell", "type", "original", "group", "value")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")
        for key, label, width in (("sheet", "シート", 115), ("cell", "セル", 60), ("type", "元の型", 75),
                                  ("original", "元の値（確認用）", 175), ("group", "仮名グループ", 130),
                                  ("value", "保存する値", 225)):
            self.table.heading(key, text=label, anchor="w")
            self.table.column(key, width=width, minwidth=60, stretch=key == "value")
        ui.scroll_when_needed(self.table)
        ui.scroll_when_needed(self.table, "x")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.tag_configure("masked", foreground=MASKED_FG, background="#f1f8f5")
        for index, candidate in enumerate(candidates):
            original = self.originals[index]
            self.table.insert("", "end", iid=str(index), tags=("masked",) if groups.get(SelectionStore.key(candidate)) else (), values=(
                candidate.sheet, candidate.cell, TYPE_LABELS[original.value_type], one_line(stored_text(original), 100),
                groups.get(SelectionStore.key(candidate)) or "元のまま", one_line(stored_text(candidate), 200)))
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
        self.geometry(f"{min(720, self.winfo_screenwidth()-40)}x335")
        self.minsize(560, 320)
        frame = ttk.Frame(self, padding=(22, 16))
        frame.pack(fill="both", expand=True)
        ui.steps(frame, 3)
        ttk.Label(frame, text=f"{count} 件のセルを保存しました", style="Title.TLabel").pack(anchor="w", pady=(12, 5))
        message = "手動で保存しました．AIに共有する場合は，AIからの依頼画面で共有するセルを選んでください．"
        ttk.Label(frame, text=message,
                  wraplength=490).pack(anchor="w")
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
                 share: bool = False):
        self.root = root
        self.suggestion = suggestion or Suggestion()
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
        self.saves: list[tuple[str, frozenset]] = []  # (spreadsheet ID, cells) of every file written
        self.share = share
        self.release: tuple[dict, str | None] | None = None
        self.unsaved_at_close = 0
        self._badges: tuple = ()
        self.id_text = tk.StringVar()
        self.range_text = tk.StringVar()
        self.status = tk.StringVar(value="共有するセルは自分で選びます．保存しても自動送信されません．")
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
        width = min(1240, max(640, root.winfo_screenwidth() - 80))
        height = min(780, max(480, root.winfo_screenheight() - 120))
        root.geometry(f"{width}x{height}")
        root.minsize(640, 480)
        ui.configure(root)
        outer = ttk.Frame(root, padding=(18, 12))
        outer.pack(fill="both", expand=True)
        ui.steps(outer, 1)
        self.source = ttk.Frame(outer)
        self.source.pack(fill="x", pady=(0, 9))
        if self.project:
            ttk.Label(self.source, text=f"案件　{self.project.name}", style="Strong.TLabel",
                      wraplength=220).pack(side="left", padx=(0, 12))
        self.source_label = ttk.Label(self.source, text="URL または ID", style="Strong.TLabel")
        self.source_label.pack(side="left", padx=(0, 10))
        self.id_entry = ttk.Entry(self.source, textvariable=self.id_text)
        self.id_entry.pack(side="left", fill="x", expand=True)
        self.source_button = ttk.Button(self.source, text="開く", style="Primary.TButton", command=self.on_id_submit)
        self.source_button.pack(side="right", padx=(8, 0))

        # The footer is packed before the body so a short window can never squeeze it out.
        footer = ttk.Frame(outer)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        ui.divider(outer, side="bottom", pady=(6, 0))
        self.save_button = ttk.Button(footer, text="保存内容を確認", style="Primary.TButton", command=self.save, state="disabled")
        self.save_button.pack(side="right")
        ttk.Button(footer, text="選択をすべて解除", style="Plain.TButton", command=self.clear_all).pack(side="right", padx=8)
        ttk.Label(footer, textvariable=self.count_text, style="Strong.TLabel").pack(side="left")
        notices = ttk.Frame(outer)
        notices.pack(side="bottom", fill="x")
        self.retry_button = ttk.Button(notices, text="再試行", command=self.retry, state="disabled")

        self.notice_label = status = ttk.Label(notices, textvariable=self.status, style="Status.TLabel", wraplength=500)
        status.pack(side="left", fill="x", expand=True)
        notices.bind("<Configure>", lambda e: status.configure(wraplength=max(180, e.width - 110)))
        self._build_suggestions(outer)

        body = ttk.PanedWindow(outer, orient="horizontal")
        body.pack(side="top", fill="both", expand=True)
        left = ttk.Frame(body)
        ttk.Label(left, text="シート", style="Strong.TLabel").pack(anchor="w", pady=(4, 8))
        list_frame = ttk.Frame(left)
        list_frame.pack(fill="both", expand=True)
        self.sheet_list = tk.Listbox(list_frame, width=15, exportselection=False, activestyle="none",
                                     background=ui.PAPER, foreground=ui.INK, selectbackground=ui.TINT,
                                     selectforeground=ui.BLUE, selectborderwidth=0, font="TkDefaultFont",
                                     borderwidth=0, relief="flat", highlightthickness=1,
                                     highlightbackground=ui.PAPER, highlightcolor=ui.BLUE)
        ui.scroll_when_needed(self.sheet_list)
        ui.scroll_when_needed(self.sheet_list, "x")
        self.sheet_list.pack(side="left", fill="both", expand=True)
        self.sheet_list.bind("<<ListboxSelect>>", self.on_sheet_click)
        body.add(left, weight=0)

        right = ttk.Frame(body, padding=(9, 0, 0, 0))
        toolbar = ttk.Frame(right)
        toolbar.pack(fill="x", pady=(0, 7))
        bar = ttk.Frame(toolbar)
        bar.pack(side="top", fill="x", pady=(0, 5))
        ttk.Label(bar, text="表示範囲", style="Hint.TLabel").pack(side="left")
        self.range_entry = ttk.Entry(bar, textvariable=self.range_text, width=18)
        self.range_entry.pack(side="left", padx=(6, 4))
        self.range_entry.bind("<Return>", lambda _e: self.on_range_submit())
        move_hint = ttk.Label(bar, text="セル位置を入力して Enter で移動", style="Hint.TLabel")
        move_hint.pack(side="left")
        mode = ttk.Frame(toolbar)
        mode.pack(fill="x")
        ttk.Label(mode, text="仮名化", style="Strong.TLabel").pack(side="left")
        self.scope = ttk.Combobox(mode, width=12, values=("現在の列", "現在の行", "直前の範囲", "全シート"))
        self.scope.current(0)
        self.scope.pack(side="left", padx=4)
        ttk.Label(mode, text="グループ").pack(side="left")
        self.group = ttk.Combobox(mode, width=10, values=(DEFAULT_GROUP,))
        self.group.set(DEFAULT_GROUP)
        self.group.pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(mode, text="仮名化…", style="Soft.TButton", width=7, command=self.change_mask).pack(side="left")
        ttk.Button(mode, text="解除…", width=5, command=lambda: self.change_mask(clear=True)).pack(side="left")
        def fit_tools(event):
            wide = event.width >= bar.winfo_reqwidth() - (move_hint.winfo_reqwidth() if move_hint.winfo_manager() else 0) + mode.winfo_reqwidth() + 45
            if wide and move_hint.winfo_manager():
                move_hint.pack_forget()
                bar.pack_configure(side="left", pady=0, padx=(0, 16))
            elif not wide and not move_hint.winfo_manager():
                bar.pack_configure(side="top", pady=(0, 5), padx=0)
                move_hint.pack(side="left")

        toolbar.bind("<Configure>", fit_tools)
        detail = ttk.Label(right, textvariable=self.detail_text, style="Status.TLabel", justify="left")
        detail.pack(side="bottom", fill="x", pady=(5, 0))
        right.bind("<Configure>", lambda e: detail.configure(wraplength=max(240, e.width - 12)))
        self.grid = GridView(right, self.store.get, self.store.is_loaded, self.store.is_selected, self.store.group_for,
                             self.on_toggle, self.on_restore, self.on_focus_cell, self.on_view, self.status.set)
        self.grid.on_header = self.scope.set
        self.grid.show_message("URL または ID を貼り付けると，ここにシートが表示されます．")
        self.grid.pack(side="top", fill="both", expand=True)
        body.add(right, weight=1)

        self.id_entry.bind("<Escape>", self.cancel_source)
        self.id_entry.bind("<Return>", lambda _e: self.on_id_submit())
        self.id_entry.bind("<<Paste>>", self._schedule_submit)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if self.suggestion.spreadsheet_id:
            self.id_text.set(self.suggestion.spreadsheet_id)
            if self.share:
                self.id_entry.configure(state="readonly")
                self.source_label.configure(text="対象ID")
                self.status.set("案件と対象IDを確認し，「開く」でシートを読み込んでください．")
                self.source_button.focus_set()
            else:
                self.submit_timer = self.root.after_idle(self.on_id_submit)
        else:
            self.id_entry.focus_set()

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
        self.id_entry.configure(state="readonly", style="Loaded.TEntry")
        if self.share:
            self.source_button.configure(text="対象固定", state="disabled", style="Plain.TButton")
        else:
            self.source_button.configure(text="切り替え", command=self.edit_source, style="Plain.TButton")

    def edit_source(self):
        self.id_entry.configure(state="normal", style="TEntry")
        self.source_label.configure(text="URL または ID", style="Strong.TLabel")
        self.source_button.configure(text="開く", command=self.on_id_submit, style="Primary.TButton")
        self.id_entry.focus_set()
        self.id_entry.selection_range(0, "end")

    def _build_suggestions(self, parent) -> None:
        self.proposal = ttk.Frame(parent)
        self.proposal.pack(fill="x")
        self.refresh_suggestions()

    def refresh_suggestions(self) -> None:
        for child in self.proposal.winfo_children():
            child.destroy()
        s = self.active_suggestion()
        if s != self.suggestion and self.store.spreadsheet_id:
            ttk.Label(self.proposal, text="シートを切り替えたため，元のシート用の提案範囲と保存名は使いません．").pack(anchor="w")
        if s.ranges:
            row = ttk.Frame(self.proposal)
            row.pack(fill="x", pady=(0, 5))
            ttk.Label(row, text="AI の提案（青枠）", style="Proposal.TLabel").pack(side="left", padx=(0, 8))
            choices = ttk.Combobox(row, state="readonly", values=[r.a1 for r in s.ranges])
            self.range_choices = choices
            choices.current(0)

            def go(_event=None):
                if choices.current() >= 0:
                    self.show_suggested(s.ranges[choices.current()])

            if s.groups:
                ttk.Button(row, text="提案どおりに仮名化…", style="Soft.TButton", command=lambda: self.change_mask(proposed=True)).pack(side="right")
            ttk.Button(row, text="範囲へ移動", command=go).pack(side="right", padx=4)
            choices.pack(side="left", fill="x", expand=True)
            choices.bind("<<ComboboxSelected>>", go)
        description = s.description()
        if description:
            panel = ttk.Frame(self.proposal)
            panel.pack(fill="x", pady=(0, 6))
            box = tk.Text(panel, font="TkDefaultFont", height=min(3, description.count("\n") + 2),
                          wrap="char", padx=10, pady=5, borderwidth=0, relief="flat", bg=ui.SUBTLE, fg=ui.INK)
            ui.scroll_when_needed(box)
            box.insert("1.0", description)
            box.configure(state="disabled")
            box.pack(fill="x", expand=True)

    def update_proposal_counts(self):
        ranges = self.active_suggestion().ranges
        if not ranges:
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

    def _open_sheet(self, sheet: SheetInfo, start: tuple[int, int] = (1, 1), highlight: CellRange | None = None) -> None:
        self.current = sheet
        index = next(i for i, s in enumerate(self.sheets) if s.title == sheet.title)
        if self.sheet_list.curselection() != (index,):
            self.sheet_list.selection_clear(0, "end")
            self.sheet_list.selection_set(index)
            self.sheet_list.see(index)
        self.detail_key = None
        self.detail_text.set("✓ 元の値で保存　　〈仮名〉仮名で保存　　クリックで選択・解除")
        self.scope.current(0)
        self.grid.proposals = self.active_suggestion().ranges
        if not highlight:
            highlight = next((a for a in self.grid.proposals if a.sheet == sheet.title), None)
        if highlight in self.grid.proposals:
            self.range_choices.current(self.grid.proposals.index(highlight))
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

    def _schedule_submit(self, event):
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
        self.submit_timer = self.root.after(60, self.on_id_submit)

    def on_id_submit(self) -> None:
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
            self.submit_timer = None
        # Every submission supersedes any pending sheet list, even a return
        # to the currently loaded spreadsheet or a cancelled switch.
        token = self._next_request()
        self.retry_id = None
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
                self.show_source()
            self.retry_id = spreadsheet_id
            self.set_retry(True, "一覧を再試行")
            self._idle(describe_error(exc))
            return
        self.store.reset(spreadsheet_id, [sheet.title for sheet in sheets])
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
        self.detail_text.set("✓ 元の値で保存　　〈仮名〉仮名で保存　　クリックで選択・解除")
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
        if self.detail_key and not window.contains(self.detail_key):
            self.detail_key = None
            self.detail_text.set("✓ 元の値で保存　　〈仮名〉仮名で保存　　クリックで選択・解除")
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
        self.set_retry(False)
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
        message = f"{box.sheet} のセルを読み込みました"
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

    def on_restore(self, key, selected: bool, masked: bool | str) -> None:
        self.store.restore(key, selected, masked)
        self.refresh_selection()

    def mask_scope(self):
        """Resolve the requested scope without loading any additional cells."""
        scope = self.scope.get().strip().upper()
        if scope == "全シート":
            return None, scope
        if not self.current:
            raise ValueError("シートを選んでください")
        title = self.current.title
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
        action = "元の値に戻します" if clear else "仮名にします"
        text = "\n".join(names + [f"選択済みの {len(changed)} 件を{action}．選択範囲は変わりません．"])
        if not clear:
            text += "\n真偽値と後から選ぶセルは対象外です．"
            text += "\n同じグループで型と値が同じセルには，シートをまたいで同じ仮名を使います．"
        if warnings:
            text += "\n" + "\n".join(warnings)
        if not messagebox.askokcancel("仮名化の確認", text, parent=self.root):
            return
        self.store.apply_groups(changed)
        if len(set(changed.values())) == 1 and not clear:
            self.group.set(next(iter(changed.values())))
        self.refresh_selection()
        self.status.set("仮名化を解除しました" if clear else "仮名化しました．保存前に元の値と仮名を確認できます．")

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
    def confirm_values(self, candidates: list[Candidate]) -> bool | str:
        expected = self.store.mask_targets(self.active_suggestion().groups)
        mismatch = sum(self.store.group_for(key) != group for key, group in expected.items())
        issues = self.store.warnings()
        if mismatch:
            issues.append(f"提案と仮名化の設定が異なるセルが {mismatch} 件あります．元の値で保存するセルに注意してください．")
        originals = [self.store.get(*self.store.key(c)) for c in candidates]
        groups = dict(self.store.selected_keys())
        if issues and not messagebox.askokcancel("保存前の確認", "\n".join(issues) + "\n保存内容の確認に進みますか？", parent=self.root):
            return False
        return ConfirmDialog(self.root, candidates, sum(bool(g) for g in groups.values()),
                             originals=originals, groups=groups, share=self.share).show()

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
        # The dialogs below keep the event loop running, so a background load can change the store meanwhile.
        # Everything saved and recorded comes from this snapshot: exactly what the person confirmed.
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
        if not messagebox.askyesno(
            "AIに共有", f"案件　{self.project.name}\n対象ID　{sid}\n保存先　shared/{name or '自動採番'}\n\n"
            f"確認した {len(payload['cells'])} 件のセルをAIに共有しますか？",
            parent=self.root, default="no",
        ):
            return
        # Execution checks grants again before publishing this exact snapshot.
        self.release = payload, name
        self.root.destroy()

    def on_close(self) -> None:
        if self.store.count and self.store.selected_keys() != self.saved_keys and not messagebox.askokcancel(
            "確認", f"選択内容に未保存の変更があります（現在 {self.store.count} 件）．保存せずに閉じますか？", parent=self.root,
        ):
            return
        self.unsaved_at_close = len(self.store.selected_keys() - self.saved_keys)  # a cell chosen again with another masking counts
        if self.view_timer is not None:
            self.root.after_cancel(self.view_timer)
        if self.submit_timer is not None:
            self.root.after_cancel(self.submit_timer)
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
    if suggestion != Suggestion():  # launched with a proposal: tell the one who made it what came of it
        print(outcome_report(suggestion, app.saves, app.unsaved_at_close))


if __name__ == "__main__":
    main()
