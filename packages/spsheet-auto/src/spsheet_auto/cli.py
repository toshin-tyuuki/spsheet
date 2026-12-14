"""On-demand access management UI. Network requests run from spsheet-read/write."""
import argparse
import sqlite3
import sys
import time


def managed_books(store):
    return sorted({row[0] for row in store.db.execute(
        "SELECT book FROM jobs UNION SELECT book FROM rules UNION SELECT book FROM headers "
        "UNION SELECT book FROM appends UNION SELECT book FROM disclosures UNION SELECT book FROM managed"
    )})


def dashboard(store):
    import tkinter as tk
    from tkinter import messagebox, ttk

    from spsheet_core import permissions, review_style

    root = tk.Tk()
    root.title("spsheet  |  許可と履歴")
    root.geometry("900x620")
    root.minsize(680, 440)
    review_style.configure(root)
    box = ttk.Frame(root, padding=20)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="許可と実行履歴", style="Title.TLabel").pack(anchor="w")
    ttk.Label(box, text="この画面を閉じても許可は有効です．履歴を選ぶと，対象ファイルの許可を変更できます．",
              style="Hint.TLabel", wraplength=820).pack(anchor="w", pady=(4, 10))
    pause_var = tk.StringVar()
    pause_label = ttk.Label(box, textvariable=pause_var)
    pause_label.pack(anchor="w", pady=4)

    history = ttk.Frame(box)
    table = ttk.Treeview(history, columns=("date", "status", "ops", "id"), show="headings", height=13)
    for col, label, width in [("date", "日時", 160), ("status", "結果", 170),
                              ("ops", "操作", 250), ("id", "スプレッドシートID", 290)]:
        table.heading(col, text=label)
        table.column(col, width=width, stretch=(col in ("ops", "id")))
    scroll = ttk.Scrollbar(history, command=table.yview)
    table.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    table.pack(side="left", fill="both", expand=True)

    controls = ttk.Frame(box)
    controls.pack(fill="x", pady=(12, 0))
    ttk.Label(controls, text="ファイルID").pack(side="left", padx=(0, 6))
    book_var = tk.StringVar()
    books = ttk.Combobox(controls, textvariable=book_var, state="readonly", width=53)
    actions = ttk.Frame(box)
    actions.pack(fill="x", pady=(10, 0))

    def refresh():
        try:
            rows = store.history()
            ids = managed_books(store)
            is_paused = store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        table.delete(*table.get_children())
        for created, book, result, ops in rows:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
            table.insert("", "end", values=(stamp, result, ops, book))
        books.configure(values=ids)
        if ids and book_var.get() not in ids:
            book_var.set(ids[0])
        configure_button.configure(state="normal" if ids else "disabled")
        pause_button.configure(text="自動実行を再開" if is_paused else "自動実行を一時停止")
        pause_var.set("自動実行は一時停止中です" if is_paused else "自動実行を許可した操作は，確認画面を開かずに実行します．")

    def on_select(_event=None):
        if table.selection():
            book_var.set(table.item(table.selection()[0], "values")[3])

    table.bind("<<TreeviewSelect>>", on_select)

    def configure():
        book = book_var.get()
        if not book:
            return
        result = permissions.permissions(root, book, store.rules(book), store=store)
        if not result:
            return
        changes = result.pop("__changes__", {})
        headers, append_ids = result.pop("__scopes__", (None, None))
        disclosure = result.pop("__disclosure__", None)
        try:
            store.update(book, changes, headers=headers, append_ids=append_ids, disclosure=disclosure)
        except (ValueError, OverflowError, sqlite3.Error):
            messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
        refresh()

    def toggle_pause():
        try:
            pause = not store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        action = "停止" if pause else "再開"
        if messagebox.askyesno("自動実行の確認",
                               f"許可済みの自動実行を{action}しますか？\n"
                               "人の確認が必要な依頼は引き続き確認画面に表示します．",
                               parent=root, default="no"):
            try:
                store.set_paused(pause)
            except sqlite3.Error:
                messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
                return
            refresh()

    configure_button = ttk.Button(controls, text="許可と範囲を設定", command=configure)
    configure_button.pack(side="right", padx=(6, 0))
    books.pack(side="left", fill="x", expand=True, padx=(0, 4))
    history.pack(fill="both", expand=True, pady=(10, 0))
    pause_button = ttk.Button(actions, text="一時停止", command=toggle_pause)
    pause_button.pack(side="left", padx=5)
    ttk.Button(actions, text="更新", command=refresh).pack(side="left", padx=5)
    ttk.Button(actions, text="閉じる", command=root.destroy).pack(side="right")

    refresh()
    root.mainloop()
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-auto", description="受信，許可管理，環境診断を行います．")
    parser.add_argument("command", choices=["manage", "start", "check", "check-receiver"],
                        help="manage で許可と履歴を管理し，start で受信を開始します．check で実行環境を，check-receiver で受信側との通信を確認します．")
    args = parser.parse_args(argv)
    if args.command == "start":
        from .server import start
        return start()
    if args.command == "check":
        from .diagnostics import main as check
        return check()

    from spsheet_core import access, receiver

    if args.command == "check-receiver":
        return receiver.check_receiver()
    if receiver.enabled():
        print("許可と履歴は受信側の端末で管理してください．", file=sys.stderr)
        return 1
    return access.run(dashboard, manage=True)


if __name__ == "__main__":
    raise SystemExit(main())
