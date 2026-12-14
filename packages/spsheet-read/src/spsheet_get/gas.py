"""Apps Script sources: a private drop folder per project and spreadsheet, review, and the shared copy.

The drop folder lives under the executor home (access.home()/sources), protected by the hook.
The person places the files there; spsheet links the folder to its spreadsheet when it creates it.
Processing happens in memory, and only what the person confirmed is written to the project's
sources/ folder, under the spreadsheet's project label. Nothing here contacts Google.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

from spsheet_core import access, projects
from . import cell_exports, gas_redact

STANDALONE = "独立型スクリプト"
SOURCE_SUFFIXES = (".gs", ".js", ".html", ".htm")
MANIFEST = "appsscript.json"
MAX_FILES = 200
MAX_DEPTH = 3
MARKERS = {
    "〈秘密〉": "認証情報と判断して伏せた値．どの開示レベルでも伏せる",
    "〈文字列_…〉": "伏せた文字列．同じ値は同じ表記",
    "〈テキスト_…〉": "伏せたHTMLの本文",
    "〈未解決シート_…〉": "どのスプレッドシートのタブか確定できなかったタブ名",
    "〈未解決名前付き範囲_…〉": "どのスプレッドシートのものか確定できなかった名前付き範囲",
    "〈ファイルID_…〉・〈スクリプトID_…〉": "スプレッドシート以外のファイルやライブラリのID",
    "〈正規表現_…〉・〈コメント〉・〈パス〉・〈クエリ〉": "伏せた正規表現，コメント，URLのパスとクエリ",
    "〈不明〉": "解析できなかった字句",
    "<spreadsheet-…>・シート_…・名前付き範囲_…": "限定開示の構造と共通の仮名．同じ仮名は同じ対象を指す",
}
LIMITS = [
    "隠蔽後のソースは実行用ではない．JavaScriptの行番号は原本に対応する．",
    "参照先の解決は，SpreadsheetApp.getActiveSpreadsheet()，openById()，openByUrl() と，一度だけ代入される定数に限る．",
    "文字列の生成や外部データから組み立てた値は検出できない場合がある．構文を解析できないファイルは共有しない．",
    "関数名・変数名・プロパティ名は原本のまま残る．",
]


@dataclass
class Bundle:
    spreadsheet_id: str | None
    title: str
    folder: Path
    disclosure: str
    label: str
    results: list
    skipped: list
    revealed: frozenset = frozenset()  # spreadsheets whose names and IDs are shown in detail
    originals: dict | None = None  # SHA-256 of each original read, kept by the executor only

    @property
    def shared(self):
        return [r for r in self.results if r.text is not None]

    def manifest(self, pseudonyms):
        counts = {}
        for result in self.results:
            for key, value in result.counts.items():
                if value:
                    counts[key] = counts.get(key, 0) + value
        spreadsheet = None
        if self.spreadsheet_id:
            spreadsheet = self.spreadsheet_id if self.spreadsheet_id in self.revealed else pseudonyms.spreadsheet(self.spreadsheet_id)
        return {
            "format": "spsheet-gas-v1",
            "shared_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "disclosure": self.disclosure,
            "binding": "container" if self.spreadsheet_id else "standalone",
            "spreadsheet": spreadsheet,
            # Every shared file with its digest: a missing or altered file is evident to the reader.
            "files": [{"name": r.name, "status": "shared" if r.text is not None else "withheld",
                       **({"sha256": hashlib.sha256(r.text.encode("utf-8")).hexdigest()} if r.text is not None
                          else {"reason": r.reason}),
                       "hidden": {k: v for k, v in r.counts.items() if v}}
                      for r in self.results],
            # Names of files spsheet does not process stay with the person: they need not be code.
            "skipped_files": len(self.skipped),
            "hidden": counts,
            "references": [ref for r in self.results if r.text is not None for ref in r.references],
            "markers": MARKERS,
            "limits": LIMITS,
        }


def private_root(project) -> Path:
    home = projects.direct(access.home())
    return projects.direct(projects.direct(home / "sources") / projects.component(project.name))


def _metadata(folder):
    try:
        data = json.loads(projects.direct(folder / "spreadsheet.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def find(root, spreadsheet_id):
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.is_symlink() or child.is_junction() or not child.is_dir():
                continue
            if _metadata(child).get("spreadsheet_id") == spreadsheet_id:
                return child
    return None


def spreadsheet_of(project, label, pseudonyms):
    """The spreadsheet ID behind a shared folder's label; None for the standalone folder."""
    if label == STANDALONE:
        return None
    root = private_root(project)
    for child in sorted(root.iterdir()) if root.is_dir() else ():
        linked = child.is_symlink() or child.is_junction()
        sid = _metadata(child).get("spreadsheet_id") if child.is_dir() and not linked else None
        if isinstance(sid, str) and pseudonyms.spreadsheet(sid)[1:-1] == label:
            return sid
    raise ValueError("共有元のスプレッドシートを特定できません．")


def folder_name(title, spreadsheet_id):
    clean = re.sub(r"[^\w ・（）()「」【】、。.-]", "_", title or "")[:40].strip(" ._-")
    for name in (f"{clean}（{spreadsheet_id[:6]}）", f"スプレッドシート（{spreadsheet_id[:6]}）"):
        try:
            return projects.component(name)
        except ValueError:
            continue
    return f"spreadsheet-{spreadsheet_id[:6]}"


def ensure_folder(project, spreadsheet_id=None, title=None) -> Path:
    """The person's drop folder. Created once per spreadsheet and found again by its ID, not its name."""
    root = private_root(project)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    projects.direct(root / STANDALONE).mkdir(mode=0o700, exist_ok=True)
    projects.direct(root / STANDALONE / "gas").mkdir(mode=0o700, exist_ok=True)
    if spreadsheet_id is None:
        return root / STANDALONE
    existing = find(root, spreadsheet_id)
    if existing is not None:
        return existing
    base = folder_name(title, spreadsheet_id)
    folder, number = root / base, 1
    while folder.exists():
        number += 1
        folder = root / f"{base}-{number}"
    folder.mkdir(mode=0o700)
    (folder / "gas").mkdir(mode=0o700)
    with (folder / "spreadsheet.json").open("x", encoding="utf-8") as out:
        json.dump({"spreadsheet_id": spreadsheet_id, "title": title or ""}, out, ensure_ascii=False, indent=2)
    return folder


def read_sources(folder):
    """{relative name: text} for the files spsheet processes, (name, reason) for the rest, and {name: bytes}."""
    files, skipped, raw = {}, [], {}
    gas = projects.direct(folder / "gas")
    if not gas.is_dir():
        return files, skipped, raw
    def candidates(directory, depth):
        for path in sorted(directory.iterdir()):
            if path.is_symlink() or path.is_junction():
                skipped.append((path.relative_to(gas).as_posix(), "リンクは読みません．"))
            elif path.is_dir():
                if depth < MAX_DEPTH:
                    yield from candidates(path, depth + 1)
                else:
                    skipped.append((path.relative_to(gas).as_posix(), "フォルダが深すぎます．"))
            elif path.is_file():
                yield path

    for path in candidates(gas, 1):
        name = path.relative_to(gas).as_posix()
        if path.name == ".clasp.json":
            skipped.append((name, "claspの設定ファイルは共有しません．"))
            continue
        if not (path.suffix.lower() in SOURCE_SUFFIXES or path.name == MANIFEST):
            skipped.append((name, "対象外のファイルです．"))
            continue
        try:
            for part in path.relative_to(gas).parts:
                projects.component(part)
        except ValueError:
            skipped.append((name, "使えない文字を含むファイル名です．"))
            continue
        if len(files) >= MAX_FILES:
            skipped.append((name, "ファイル数が上限を超えています．"))
            continue
        try:
            with path.open("rb") as source:
                data = source.read(gas_redact.LIMIT + 1)
        except OSError:
            skipped.append((name, "読み込めません．"))
            continue
        if len(data) > gas_redact.LIMIT:
            skipped.append((name, "大きすぎます．"))
            continue
        try:
            files[name] = data.decode("utf-8-sig").replace("\r\n", "\n")
            raw[name] = data
        except UnicodeDecodeError:
            skipped.append((name, "UTF-8として読めません．"))
    return files, skipped, raw


def digests(raw):
    return {name: hashlib.sha256(data).hexdigest() for name, data in raw.items()}


def prepare(project, spreadsheet_id, disclosure, pseudonyms, full_books=None) -> Bundle:
    """full_books: the spreadsheets whose stored limit is "full" (supports `in`). Others keep their labels."""
    folder = ensure_folder(project, spreadsheet_id)
    title = _metadata(folder).get("title", "") if spreadsheet_id else STANDALONE
    files, skipped, raw = read_sources(folder)
    context = gas_redact.Context(pseudonyms, disclosure, spreadsheet_id,
                                 full_books if full_books is not None else frozenset())
    results = gas_redact.process(files, context)
    label = pseudonyms.spreadsheet(spreadsheet_id)[1:-1] if spreadsheet_id else STANDALONE
    if spreadsheet_id and disclosure == "full":
        context.reveals(spreadsheet_id)  # the bound file's own ID in the manifest follows its limit too
    return Bundle(spreadsheet_id, title, folder, disclosure, label, results, skipped,
                  frozenset(context.revealed), digests(raw))


def _verify_tree(folder, digest):
    """Trust only the executor's digest. Never follow links or paths from an unchecked manifest."""
    manifest = projects.direct(folder / "manifest.json")
    if not manifest.is_file():
        raise ValueError("共有一覧がありません．")
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("共有記録と一致しません．")
    files = {item["name"]: item["sha256"] for item in json.loads(raw)["files"] if item["status"] == "shared"}
    dirs = {parent.as_posix() for name in files for parent in Path(name).parents if parent != Path(".")}

    def visit(root):
        for entry in root.iterdir():
            path = projects.direct(entry)
            name = path.relative_to(folder).as_posix()
            if name == "manifest.json":
                continue
            if name in dirs and path.is_dir():
                dirs.remove(name)
                visit(path)
            elif name in files and path.is_file():
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != files.pop(name):
                        raise ValueError("共有ファイルの内容が一致しません．")
            else:
                raise ValueError("共有対象外の項目があります．")

    visit(folder)
    if files or dirs:
        raise ValueError("共有ファイルが不足しています．")


def verify(project, sid, pseudonyms):
    label = pseudonyms.spreadsheet(sid)[1:-1] if sid else STANDALONE
    base = projects.direct(projects.project(project.name) / "sources")
    folder = projects.direct(projects.direct(base / projects.component(label)) / "gas")
    digest = cell_exports.gas_receipt(folder)
    if not digest:
        raise ValueError("共有記録がありません．")
    _verify_tree(folder, digest)
    return folder


def publish(project, bundle, pseudonyms) -> Path:
    """Replace the shared copy with exactly the confirmed bundle. Only processed text is written."""
    root = projects.project(project.name)
    base = projects.direct(root / "sources")
    base.mkdir(mode=0o700, exist_ok=True)
    parent = projects.direct(base / projects.component(bundle.label))
    parent.mkdir(mode=0o700, exist_ok=True)
    final = projects.direct(parent / "gas")
    # A run stopped between the two renames leaves the previous copy aside: put it back first.
    leftovers = [p for p in parent.glob(".gas-*")
                 if re.fullmatch(r"\.gas-(?:old-)?[0-9a-f]{12}", p.name)
                 and not p.is_symlink() and not p.is_junction() and p.is_dir()]
    if not final.exists():
        previous = [p for p in leftovers if p.name.startswith(".gas-old-")]
        if len(previous) > 1:
            raise ValueError("共有の復旧候補が複数あります．保存先を確認してください．")
        if previous:
            previous[0].rename(final)
            leftovers.remove(previous[0])
    for leftover in leftovers:
        shutil.rmtree(leftover)
    token = secrets.token_hex(6)
    staging = parent / f".gas-{token}"
    staging.mkdir(mode=0o700)
    old = None
    try:
        for result in bundle.shared:
            path = staging.joinpath(*result.name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="\n") as out:
                out.write(result.text)
        raw = (json.dumps(bundle.manifest(pseudonyms), ensure_ascii=False, indent=2) + "\n").encode()
        with (staging / "manifest.json").open("xb") as out:
            out.write(raw)
        digest = hashlib.sha256(raw).hexdigest()
        _verify_tree(staging, digest)
        if final.exists():
            old = parent / f".gas-old-{token}"
            final.rename(old)
        staging.rename(final)
        try:
            _verify_tree(final, digest)
            cell_exports.gas_receipt(final, digest, bundle.originals)
        except BaseException:
            final.rename(staging)
            raise
    except BaseException:
        if old is not None and not final.exists():
            old.rename(final)
            old = None
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)
    return final


def open_folder(folder):
    if sys.platform == "win32":
        os.startfile(folder)  # noqa: S606 - a local folder the person asked to open
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])


_PREVIEW_PATTERNS = (
    ("secret", re.compile(r"〈秘密〉")),
    ("warn", re.compile(r"〈(?:未解決[^〉]*|不明)〉")),
    ("pseudonym", re.compile(r"<spreadsheet-[0-9a-f]+>|(?<!未解決)(?:シート|名前付き範囲)_[0-9a-f]+")),
    ("redacted", re.compile(r"〈(?:文字列|テキスト|正規表現|ファイルID|スクリプトID|コメント|パス|クエリ|伏せ字)[^〉]*〉")),
)


class GasReview:
    """The person checks what will be shared and confirms it. Closing the window shares nothing."""

    def __init__(self, root, project, spreadsheet_id, maximum, pseudonyms, full_books=None, *,
                 on_update_disclosure=None):
        import tkinter as tk
        from tkinter import ttk
        from spsheet_core import review_style as ui

        self.root, self.project, self.spreadsheet_id = root, project, spreadsheet_id
        self.maximum = maximum
        self.pseudonyms = pseudonyms
        self.full_books = full_books
        self.on_update_disclosure = on_update_disclosure
        self.result = None
        self.bundle = None
        self._last_signature = None

        root.title("GASソースの共有  |  spsheet")
        ui.configure(root)
        ui.fit_window(root, 1060, 680, min_width=760, min_height=500)

        frame = ttk.Frame(root, padding=(18, 14))
        frame.pack(fill="both", expand=True)

        # Pack bottom footer first so action buttons never get clipped.
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(frame, side="bottom", pady=(8, 0))
        self.summary = ttk.Label(frame, wraplength=960)
        self.summary.pack(side="bottom", anchor="w", pady=(6, 0))

        ttk.Button(buttons, text="今回は見送る", command=root.destroy).pack(side="left")
        self.share_button = ttk.Button(buttons, text="この内容をAIに共有", style="Primary.TButton", command=self.share)
        self.share_button.pack(side="right")

        ttk.Label(frame, text="AIに渡すGASソースを確認", style="Title.TLabel").pack(anchor="w")

        # Target & folder card
        top_card = ttk.Frame(frame, style="Card.TFrame", padding=(12, 8))
        top_card.pack(fill="x", pady=(8, 8))
        self.target = ttk.Label(top_card, style="CardStrong.TLabel", wraplength=960)
        self.target.pack(anchor="w")
        folder_row = ttk.Frame(top_card, style="CardRow.TFrame")
        folder_row.pack(fill="x", pady=(4, 0))
        ttk.Button(folder_row, text="再読み込み", command=self.reload).pack(side="right", padx=(6, 0))
        ttk.Button(folder_row, text="パスをコピー", command=self.copy_folder_path).pack(side="right", padx=(6, 0))
        ttk.Button(folder_row, text="フォルダを開く", command=self.open).pack(side="right", padx=(8, 0))
        self.folder = ttk.Label(folder_row, style="CardHint.TLabel", wraplength=540)
        self.folder.pack(side="left", fill="x", expand=True)

        # Disclosure level switcher (supports switching between limited and full in place)
        initial_level = "full" if (maximum == "full" and spreadsheet_id) else "limited"
        self.choice = tk.StringVar(root, value=initial_level)
        levels = ttk.LabelFrame(frame, text="開示レベル（認証情報は常に伏せます）", padding=(10, 6))
        levels.pack(fill="x", pady=(0, 8))
        row_limited = ttk.Frame(levels)
        row_limited.pack(fill="x")
        ttk.Radiobutton(
            row_limited, text="限定　文字列・コメント・タブ名などを伏せる",
            variable=self.choice, value="limited", command=self._on_level_change,
        ).pack(side="left")
        if spreadsheet_id:
            self.lower_limit_button = ttk.Button(
                row_limited, text="開示上限を「限定」に戻す", style="Plain.TButton",
                command=self._lower_limit,
            )
            if self.maximum == "full" and self.on_update_disclosure is not None:
                self.lower_limit_button.pack(side="right")
            ttk.Radiobutton(
                levels,
                text="詳細　認証情報以外の文字列とコメントを含める（他ファイルのタブ名やIDはそのファイルの上限に従う）",
                variable=self.choice, value="full", command=self._on_level_change,
            ).pack(anchor="w", pady=(3, 0))
        else:
            self.lower_limit_button = None

        # Legend for redacted markers
        legend = ttk.Frame(frame)
        legend.pack(fill="x", pady=(0, 6))
        ttk.Label(legend, text="プレビュー凡例：", style="Hint.TLabel").pack(side="left")
        for text, bg, fg in (
            ("〈秘密〉認証情報", ui.DANGER_BG, ui.DANGER_FG),
            ("〈文字列…〉伏せ字", ui.OK_BG, ui.OK_FG),
            ("シート_… 共通仮名", ui.TINT, ui.BLUE),
            ("〈未解決…〉未確定参照", ui.WARN_BG, ui.WARN_FG),
        ):
            tk.Label(legend, text=f" {text} ", bg=bg, fg=fg, font="TkDefaultFont").pack(side="left", padx=(4, 0))

        # Main split view with scrollbars
        body = ttk.PanedWindow(frame, orient="horizontal")
        body.pack(fill="both", expand=True, pady=(2, 4))

        list_frame = ttk.Frame(body)
        self.files = tk.Listbox(
            list_frame, width=32, activestyle="none", exportselection=False,
            background=ui.PAPER, foreground=ui.INK, selectbackground=ui.TINT,
            selectforeground=ui.BLUE, borderwidth=0, highlightthickness=1,
            highlightbackground=ui.LINE, highlightcolor=ui.BLUE,
        )
        ui.scroll_when_needed(self.files)
        ui.scroll_when_needed(self.files, "x")
        self.files.pack(side="left", fill="both", expand=True)
        self.files.bind("<<ListboxSelect>>", lambda _e: self.show())
        body.add(list_frame, weight=0)

        preview_frame = ttk.Frame(body)
        self.preview = tk.Text(
            preview_frame, wrap="none", font="TkFixedFont", background=ui.SUBTLE, foreground=ui.INK,
            relief="flat", padx=10, pady=8, highlightthickness=1, highlightbackground=ui.LINE,
        )
        ui.scroll_when_needed(self.preview)
        ui.scroll_when_needed(self.preview, "x")
        self.preview.pack(side="left", fill="both", expand=True)
        self.preview.tag_configure("secret", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
        self.preview.tag_configure("warn", background=ui.WARN_BG, foreground=ui.WARN_FG)
        self.preview.tag_configure("pseudonym", background=ui.TINT, foreground=ui.BLUE)
        self.preview.tag_configure("redacted", background=ui.OK_BG, foreground=ui.OK_FG)
        body.add(preview_frame, weight=1)

        root.bind("<Escape>", lambda _e: root.destroy())
        root.bind("<F5>", lambda _e: self.reload())
        root.bind("<FocusIn>", self._check_folder_changes, add="+")
        root.protocol("WM_DELETE_WINDOW", root.destroy)
        # Tk prints callback tracebacks to stderr, which the AI may read: keep only the type, in the executor's log.
        root.report_callback_exception = self.failed
        self.reload()

    def _folder_signature(self):
        if not self.bundle:
            return None
        gas_dir = self.bundle.folder / "gas"
        if not gas_dir.is_dir():
            return ()
        sig = []
        try:
            for p in sorted(gas_dir.rglob("*")):
                if p.is_file() and not p.is_symlink():
                    st = p.stat()
                    sig.append((p.relative_to(gas_dir).as_posix(), st.st_size, st.st_mtime_ns))
        except OSError:
            return None
        return tuple(sig)

    def _check_folder_changes(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        if self.bundle is None:
            return
        sig = self._folder_signature()
        if sig is not None and sig != self._last_signature:
            self.reload()

    def _on_level_change(self):
        selected = self.choice.get()
        if selected == "full" and self.maximum != "full":
            from tkinter import messagebox
            if self.on_update_disclosure is None:
                messagebox.showinfo(
                    "開示上限の変更が必要です",
                    "このファイルの開示上限は現在「限定」です．管理画面で開示上限を「詳細」に変更してください．",
                    parent=self.root,
                )
                self.choice.set("limited")
                return
            if not messagebox.askyesno(
                "開示上限を「詳細」に変更",
                "このファイルの開示上限を「詳細」に変更して詳細プレビューを表示しますか？\n"
                "（認証情報以外の文字列やコメントも含まれます．あとから「限定」に戻せます．）",
                parent=self.root, default="no",
            ):
                self.choice.set("limited")
                return
            try:
                ok = self.on_update_disclosure("full")
            except Exception as exc:
                access.record_error(exc)
                messagebox.showerror("変更できません", "開示上限を変更できませんでした．", parent=self.root)
                self.choice.set("limited")
                return
            if not ok:
                self.choice.set("limited")
                return
            self.maximum = "full"
            if self.lower_limit_button is not None and not self.lower_limit_button.winfo_manager():
                self.lower_limit_button.pack(side="right")
        self.reload()

    def _lower_limit(self):
        from tkinter import messagebox
        if self.on_update_disclosure is None:
            return
        try:
            if self.on_update_disclosure("limited"):
                self.maximum = "limited"
                if self.lower_limit_button is not None:
                    self.lower_limit_button.pack_forget()
                self.choice.set("limited")
                self.reload()
        except Exception as exc:
            access.record_error(exc)
            messagebox.showerror("変更できません", "開示上限を変更できませんでした．", parent=self.root)

    def failed(self, _type, exc, _traceback):
        access.record_error(exc)
        self.bundle = None
        self.share_button.configure(state="disabled")
        self.summary.configure(text="ソースを処理できませんでした．ファイルを確認して「再読み込み」を押してください．")

    def reload(self):
        previous_name = None
        selected = self.files.curselection()
        if selected and hasattr(self, "entries") and selected[0] < len(self.entries):
            previous_name = self.entries[selected[0]].name
        self.bundle = prepare(self.project, self.spreadsheet_id, self.choice.get(), self.pseudonyms, self.full_books)
        self._last_signature = self._folder_signature()
        bundle = self.bundle
        what = f"対象　{bundle.title or 'スプレッドシート'}（{self.spreadsheet_id}）" if self.spreadsheet_id else f"対象　{STANDALONE}"
        self.target.configure(text=f"案件　{self.project.name}　｜　{what}")
        self.folder.configure(text=f"配置フォルダ　{bundle.folder / 'gas'}（ファイルを配置して戻ると自動で再読み込みします）")
        self.files.delete(0, "end")
        self.entries = []
        restore_idx = 0
        for result in bundle.results:
            mark = "共有" if result.text is not None else "非開示"
            count = sum(result.counts.values())
            suffix = f"  [伏せ字 {count}]" if count else ""
            idx = len(self.entries)
            if result.name == previous_name:
                restore_idx = idx
            self.files.insert("end", f"{mark}　{result.name}{suffix}")
            self.entries.append(result)
        for name, reason in bundle.skipped:
            self.files.insert("end", f"対象外　{name}")
            self.entries.append(gas_redact.Result(name, None, reason))
        hidden = sum(sum(r.counts.values()) for r in bundle.results)
        secrets_found = sum(r.counts.get("secret", 0) for r in bundle.results)
        withheld = len(bundle.results) - len(bundle.shared) + len(bundle.skipped)
        self.summary.configure(text=(
            f"共有 {len(bundle.shared)} ファイル，共有しない項目 {withheld} 件．伏せた箇所 {hidden}（うち認証情報 {secrets_found}）．"
            "伏せ字の漏れがないか確認してください．ファイル名・関数名・変数名は原本のまま残ります．"
            if bundle.results or bundle.skipped else "配置フォルダにGASのファイルがありません．「フォルダを開く」から .gs / .js / .html / appsscript.json を配置してください．"))
        self.share_button.configure(state="normal" if bundle.shared else "disabled")
        if self.entries:
            self.files.selection_set(restore_idx)
            self.files.see(restore_idx)
        self.show()

    def show(self):
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        selected = self.files.curselection()
        if selected:
            result = self.entries[selected[0]]
            text = result.text if result.text is not None else f"（共有しません）{result.reason}"
            self.preview.insert("1.0", text)
            if result.text is not None:
                for tag, pattern in _PREVIEW_PATTERNS:
                    for match in pattern.finditer(text):
                        self.preview.tag_add(tag, f"1.0+{match.start()}c", f"1.0+{match.end()}c")
        self.preview.configure(state="disabled")

    def copy_folder_path(self):
        if not self.bundle:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(self.bundle.folder / "gas"))
            self.summary.configure(text="配置フォルダのパスをコピーしました．")
        except Exception:
            pass

    def open(self):
        try:
            open_folder(self.bundle.folder / "gas")
        except OSError:
            pass

    def share(self):
        from tkinter import messagebox
        bundle = self.bundle
        if not bundle or not bundle.shared:
            return
        level = "詳細" if bundle.disclosure == "full" else "限定"
        if messagebox.askyesno("AIに共有", f"案件　{self.project.name}\n{len(bundle.shared)} ファイルを{level}開示でAIに共有します．"
                               "同じ配置フォルダから以前に共有したGASソースは置き換えます．", parent=self.root):
            self.result = bundle
            self.root.destroy()


def review(project, spreadsheet_id, maximum, pseudonyms, full_books=None, *, on_update_disclosure=None):
    import tkinter as tk

    root = tk.Tk()
    try:
        app = GasReview(root, project, spreadsheet_id, maximum, pseudonyms, full_books,
                        on_update_disclosure=on_update_disclosure)
        root.wait_window(root)
        return app.result
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass
