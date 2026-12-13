"""Run the inbox independently of the submitting AI."""
import argparse
from collections import deque
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import sys

from spsheet_core import default_inbox, protection
from spsheet_write.changes import LIMIT, ReviewError, parse_plan
from spsheet_write.cli import writer
from .engine import Store, process


def validate(inbox, key, home):
    if not inbox.is_absolute() or not key.is_absolute() or not inbox.is_dir() or not key.is_file():
        raise ReviewError("受信フォルダと鍵の場所を確認してください．")
    if inbox == default_inbox() and inbox.resolve() != inbox.parent.resolve() / inbox.name:
        raise ReviewError("既定の受信フォルダにリンクは使えません．")
    shared = inbox.resolve()
    if (home.resolve().is_relative_to(shared) or shared.is_relative_to(home.resolve())
            or key.resolve().is_relative_to(shared) or Path(__file__).resolve().is_relative_to(shared)):
        raise ReviewError("受信フォルダを設定・鍵・実行コードの保管場所から分けてください．")


DELIVERY = re.compile(r"(?:(\d{20})-)?[0-9a-f]{32}(?:\.review)?\.spsheet")


class Inbox:
    def __init__(self, folder, seen):
        self.folder = folder
        self.seen = seen
        self.pending = deque()

    def scan(self):
        entries = []
        for path in self.folder.glob("*.spsheet"):
            if path.name in self.seen:
                continue
            match = DELIVERY.fullmatch(path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            # Older senders only recorded the time in the file metadata.
            stamp = int(match[1]) if match[1] else path.stat().st_mtime_ns
            entries.append((stamp, path.name))
        self.pending.extend(name for _, name in sorted(entries))

    def receive(self):
        if not self.pending:
            self.scan()
        while self.pending:
            name = self.pending[0]
            path = self.folder / name
            if path.is_symlink() or not path.is_file() or path.resolve().parent != self.folder:
                self.pending.popleft()
                continue
            with path.open("rb") as stream:
                raw = stream.read(LIMIT+1)
            self.pending.popleft()
            self.seen.add(name)
            plan, project = parse_plan(raw, delivery=True)
            return plan, name.endswith(".review.spsheet"), name, project
        return None


def dashboard(store, inbox, connect):
    import tkinter as tk
    from tkinter import ttk, messagebox
    from spsheet_core import review_style as ui
    from .gui import date, permissions

    root = tk.Tk()
    root.title("spsheet  |  自動実行")
    ui.configure(root)
    box = ttk.Frame(root, padding=22)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="自動実行と履歴", style="Title.TLabel").pack(anchor="w")
    ttk.Label(box, text=f"受信フォルダ　{inbox}", wraplength=740, style="Hint.TLabel").pack(anchor="w", pady=6)
    status = ttk.Label(box, text="受信待ちです．この画面を閉じると受信を停止します．", wraplength=740)
    status.pack(anchor="w", pady=8)
    table = ttk.Frame(box)
    table.pack(fill="both", expand=True)
    history = ttk.Treeview(table, columns=("date", "status", "ops", "id"), show="headings", height=10)
    for col, name, width in [("date", "受信日時", 152), ("status", "結果", 148),
                             ("ops", "操作", 220), ("id", "ファイルID", 240)]:
        history.heading(col, text=name)
        history.column(col, width=width)
    scroll = ttk.Scrollbar(table, command=history.yview)
    history.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    history.pack(fill="both", expand=True)
    controls = ttk.Frame(box)
    controls.pack(fill="x", pady=(14, 0))
    books = ttk.Combobox(controls, state="readonly", width=49)
    books.pack(side="left")
    busy = False
    queue = Inbox(inbox, store.received())

    def refresh():
        history.delete(*history.get_children())
        for created, book, result, ops in store.history():
            history.insert("", "end", values=(date(created), result, ops, book))
        ids = [r[0] for r in store.db.execute("SELECT book FROM jobs UNION SELECT book FROM rules")]
        books.configure(values=ids)
        if ids and not books.get():
            books.current(0)

    def select(event):
        if history.selection():
            books.set(history.set(history.selection()[0], "id"))

    history.bind("<<TreeviewSelect>>", select)

    def configure():
        nonlocal busy
        book = books.get()
        if busy or not book:
            return
        busy = True
        try:
            updates = permissions(root, book, store.rules(book))
            if updates:
                store.update(book, updates)
                status.configure(text="設定を保存しました．次に処理する提案から反映します．")
        finally:
            busy = False

    ttk.Button(controls, text="許可を管理", command=configure).pack(side="left", padx=6)
    def stop():
        if not busy:
            if timer is not None:
                root.after_cancel(timer)
            root.destroy()
        else:
            status.configure(text="確認中の画面を閉じてから受信を停止してください．")

    root.protocol("WM_DELETE_WINDOW", stop)
    ttk.Button(controls, text="受信を停止して閉じる", command=stop).pack(side="right")

    def poll():
        nonlocal busy, timer
        timer = None
        if busy:
            timer = root.after(1500, poll)
            return
        busy = True
        delay = 1500
        try:
            incoming = queue.receive()
            if queue.pending:
                delay = 1
            if incoming:
                plan, require_review, filename, project = incoming
                status.configure(text="変更案を確認しています．")
                root.update_idletasks()
                outcome = process(store, plan, connect, require_review=require_review,
                                  filename=filename, project=project)
                if outcome == "受付済み":
                    status.configure(text="すでに受け付けた提案のため，再実行しません．履歴を確認してください．")
                else:
                    refresh()
                    label = f"案件　{project}　" if project else ""
                    status.configure(text=outcome + "　" + label + plan.spreadsheet_id)
                if outcome == "結果未確認":
                    messagebox.showwarning("実行結果を確認してください",
                                           "適用結果が不明です．再送前に対象ファイルを確認してください．", parent=root)
        except sqlite3.Error:
            status.configure(text="履歴を保存できないため，受信を停止しました．対象ファイルの状態を確認してください．")
            return
        except ReviewError as exc:
            status.configure(text=f"この提案は実行しません．{exc}")
        except ValueError:
            status.configure(text="提案の形式が不正です．この提案は実行しません．")
        except OSError:
            status.configure(text="受信できません．フォルダへの接続を確認してください．")
        finally:
            busy = False
        timer = root.after(delay, poll)

    refresh()
    timer = root.after(300, poll)
    root.mainloop()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-auto", description="変更案を受信します．")
    parser.add_argument("command", choices=["setup", "start"], help="setup は初回設定，start は受信と許可の管理")
    command = parser.parse_args(argv).command
    issue = protection.warning()
    if issue:
        print(f"{issue} 受信は開始していません．", file=sys.stderr)
        return 1
    home = Path.home() / ".spsheet-auto"
    config = home / "settings.json"
    try:
        if command == "setup":
            from .gui import setup_dialog
            selected = setup_dialog()
            if not selected:
                return 1
            inbox, key = map(Path, selected)
            if inbox == default_inbox():
                inbox.mkdir(mode=0o700, exist_ok=True)
            validate(inbox, key, home)
            home.mkdir(mode=0o700, exist_ok=True)
            if (home / "history.sqlite").exists() and (
                    not config.exists() or json.loads(config.read_text(encoding="utf-8")) != selected):
                from tkinter import messagebox
                if not messagebox.askokcancel("設定の変更", "受信先または鍵が変わるため，自動許可をすべて解除します．"
                                              "禁止設定と履歴は残します．", default="cancel"):
                    return 1
                old = Store(home / "history.sqlite")
                with closing(old.db), old.db:
                    old.db.execute("DELETE FROM rules WHERE mode='許可'")
                    old.db.execute("DELETE FROM managed")
            temp = config.with_suffix(".tmp")
            temp.write_text(json.dumps(selected), encoding="utf-8")
            temp.replace(config)
        else:
            if not config.is_file():
                raise ReviewError("初回は spsheet-auto setup を実行してください．")
            inbox, key = map(Path, json.loads(config.read_text(encoding="utf-8")))
            validate(inbox, key, home)
        store = Store(home / "history.sqlite")
        with closing(store.db):
            dashboard(store, inbox.resolve(), lambda: writer(str(key)))
        return 0
    except ReviewError as exc:
        print(exc, file=sys.stderr)
    except Exception:
        print("自動実行を開始できません．受信設定と画面の状態を確認してください．", file=sys.stderr)
    return 1
