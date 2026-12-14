"""Permission-first management UI and CLI entry points for spsheet-auto."""
import argparse
import queue
import sqlite3
import sys
import threading
import time

from spsheet_core import access, extract_id


def managed_books(store):
    return sorted({row[0] for row in store.db.execute(
        "SELECT book FROM books UNION SELECT book FROM jobs UNION SELECT book FROM rules "
        "UNION SELECT book FROM headers UNION SELECT book FROM appends "
        "UNION SELECT book FROM disclosures UNION SELECT book FROM managed"
    )})


def _short_id(book):
    return book if len(book) <= 14 else f"{book[:6]}…{book[-4:]}"


def _book_summary(store, book, titles):
    now = time.time()
    rules = store.rules(book)
    allowed = sum(
        1 for action, (mode, until) in rules.items()
        if mode == "許可" and action not in access.ALWAYS_REVIEWED and (not until or until > now)
    )
    denied = sum(1 for _action, (mode, _until) in rules.items() if mode == "禁止")
    limit = "詳細" if store.disclosure(book) == "full" else "限定"
    auto = "詳細" if store.auto_disclosure(book) == "full" else "限定"
    title = titles.get(book, "")
    display = f"{title}（{_short_id(book)}）" if title else book
    scopes = len(store.headers(book)) + len(store.append_ids(book))
    return {
        "book": book,
        "title": title,
        "display": display,
        "limit": limit,
        "auto": auto,
        "allowed": allowed,
        "denied": denied,
        "scopes": scopes,
    }


def dashboard(store, *, auto_fetch=True):
    import tkinter as tk
    from tkinter import messagebox, ttk

    from spsheet_core import access_scopes, permissions, review_style as ui

    root = tk.Tk()
    root.title("spsheet  |  権限と開示の管理")
    ui.configure(root)
    ui.fit_window(root, 1120, 720, min_width=680, min_height=440)

    outer = ttk.Frame(root, padding=(16, 12))
    outer.pack(fill="both", expand=True)

    # Bottom bar packed first so buttons remain visible at minimum window size.
    footer = ttk.Frame(outer)
    footer.pack(side="bottom", fill="x", pady=(8, 0))
    ui.divider(outer, side="bottom", pady=(6, 0))

    pause_button = ttk.Button(footer, text="自動実行を一時停止")
    pause_button.pack(side="left")
    refresh_button = ttk.Button(footer, text="最新の状態に更新")
    refresh_button.pack(side="left", padx=(6, 0))
    footer_status = tk.StringVar(root, value="この画面を閉じても設定は維持されます．")
    ttk.Label(footer, textvariable=footer_status, style="Hint.TLabel").pack(side="left", padx=12)
    close_button = ttk.Button(footer, text="閉じる")
    close_button.pack(side="right")

    # Top header & global pause banner
    top = ttk.Frame(outer)
    top.pack(fill="x", pady=(0, 8))
    ttk.Label(top, text="権限と開示の管理", style="Title.TLabel").pack(side="left")

    banner = ttk.Frame(outer, style="Card.TFrame", padding=(10, 6))
    banner.pack(fill="x", pady=(0, 10))
    pause_var = tk.StringVar(root)
    pause_label = ttk.Label(banner, textvariable=pause_var, style="Card.TLabel")
    pause_label.pack(side="left", fill="x", expand=True)

    notebook = ttk.Notebook(outer)
    notebook.pack(fill="both", expand=True)

    # --- Tab 1: Permissions & Disclosure (primary view) ---
    perm_tab = ttk.Frame(notebook, padding=(0, 8, 0, 0))
    notebook.add(perm_tab, text="  権限と開示の管理  ")

    # Add / register bar
    add_bar = ttk.Frame(perm_tab)
    add_bar.pack(fill="x", pady=(0, 8))
    ttk.Label(add_bar, text="対象ファイルを追加", style="Strong.TLabel").pack(side="left")
    add_var = tk.StringVar(root)
    add_entry = ttk.Entry(add_bar, textvariable=add_var)
    add_entry.pack(side="left", fill="x", expand=True, padx=(8, 6))
    add_button = ttk.Button(add_bar, text="追加して開く", style="Soft.TButton")
    add_button.pack(side="left")
    ttk.Label(add_bar, text="URL または ID を貼り付け", style="Hint.TLabel").pack(side="left", padx=(8, 0))

    paned = ttk.PanedWindow(perm_tab, orient="horizontal")
    paned.pack(fill="both", expand=True)

    # Left pane: registered spreadsheets list
    left = ttk.Frame(paned, padding=(0, 0, 8, 0))
    filter_row = ttk.Frame(left)
    filter_row.pack(fill="x", pady=(0, 6))
    ttk.Label(filter_row, text="絞り込み", style="Hint.TLabel").pack(side="left")
    book_filter = tk.StringVar(root)
    ttk.Entry(filter_row, textvariable=book_filter).pack(side="left", fill="x", expand=True, padx=(6, 0))

    book_list_frame = ttk.Frame(left)
    book_list_frame.pack(fill="both", expand=True)
    book_table = ttk.Treeview(
        book_list_frame,
        columns=("target", "limit", "auto", "grants"),
        show="headings",
        selectmode="browse",
    )
    for col, heading, width, stretch in (
        ("target", "ファイル名 / ID", 150, True),
        ("limit", "上限", 52, False),
        ("auto", "自動", 52, False),
        ("grants", "許/禁", 64, False),
    ):
        book_table.heading(col, text=heading, anchor="w")
        book_table.column(col, width=width, minwidth=44, stretch=stretch)
    ui.scroll_when_needed(book_table)
    ui.scroll_when_needed(book_table, "x")
    book_table.pack(side="left", fill="both", expand=True)
    paned.add(left, weight=2)

    # Right pane: inline permission editor for the selected spreadsheet
    right = ttk.Frame(paned, padding=(8, 0, 0, 0))
    meta_bar = ttk.Frame(right)
    meta_bar.pack(fill="x", pady=(0, 6))
    meta_status = tk.StringVar(root, value="左の一覧から対象ファイルを選ぶか，上でURL・IDを追加してください．")
    ttk.Label(meta_bar, textvariable=meta_status, style="Hint.TLabel").pack(side="left", fill="x", expand=True)
    fetch_meta_button = ttk.Button(meta_bar, text="ファイル名・タブを再取得", state="disabled")
    fetch_meta_button.pack(side="right")

    editor_host = ttk.Frame(right)
    editor_host.pack(fill="both", expand=True)
    paned.add(right, weight=3)

    # --- Tab 2: Execution History (independent view) ---
    hist_tab = ttk.Frame(notebook, padding=(0, 8, 0, 0))
    notebook.add(hist_tab, text="  実行履歴  ")

    hist_bar = ttk.Frame(hist_tab)
    hist_bar.pack(fill="x", pady=(0, 6))
    ttk.Label(hist_bar, text="検索", style="Hint.TLabel").pack(side="left")
    hist_filter = tk.StringVar(root)
    ttk.Entry(hist_bar, textvariable=hist_filter, width=28).pack(side="left", padx=(6, 10))
    ttk.Label(hist_bar, text="結果", style="Hint.TLabel").pack(side="left")
    hist_status_filter = tk.StringVar(root, value="すべて")
    hist_status_combo = ttk.Combobox(
        hist_bar, textvariable=hist_status_filter, state="readonly", width=16,
        values=("すべて", "取得・適用", "見送り・禁止・停止", "未確認・失敗"),
    )
    hist_status_combo.pack(side="left", padx=(6, 0))
    open_from_hist = ttk.Button(hist_bar, text="選択したファイルの権限を開く", style="Soft.TButton", state="disabled")
    open_from_hist.pack(side="right")

    hist_frame = ttk.Frame(hist_tab)
    hist_frame.pack(fill="both", expand=True)
    hist_table = ttk.Treeview(
        hist_frame,
        columns=("date", "status", "ops", "name", "id"),
        show="headings",
        selectmode="browse",
    )
    for col, heading, width, stretch in (
        ("date", "日時", 190, False),
        ("status", "結果", 140, False),
        ("ops", "操作", 210, True),
        ("name", "ファイル名", 200, True),
        ("id", "スプレッドシートID", 220, True),
    ):
        hist_table.heading(col, text=heading, anchor="w")
        hist_table.column(col, width=width, minwidth=80, stretch=stretch)
    ui.scroll_when_needed(hist_table)
    ui.scroll_when_needed(hist_table, "x")
    hist_table.pack(side="left", fill="both", expand=True)

    # --- State & async metadata loading ---
    state = {
        "selected_book": None,
        "editor": None,
        "tabs_cache": {},     # book -> list[tab dict]
        "fetching": set(),    # books currently being fetched
        "failed": set(),      # books whose metadata fetch failed
        "summaries": [],
        "history_rows": [],
    }
    meta_queue = queue.Queue()
    poll_after = [None]

    def poll_metadata():
        if not root.winfo_exists():
            return
        updated = False
        try:
            while True:
                book, title, tabs, error = meta_queue.get_nowait()
                state["fetching"].discard(book)
                if error is not None:
                    state["failed"].add(book)
                    if state["selected_book"] == book:
                        meta_status.set("ファイル名・タブの取得に失敗しました．接続と共有権限を確認して再取得してください．")
                        fetch_meta_button.configure(state="normal")
                    continue
                state["failed"].discard(book)
                state["tabs_cache"][book] = tabs
                if title:
                    try:
                        store.set_book_title(book, title)
                    except sqlite3.Error:
                        pass
                updated = True
                if state["selected_book"] == book:
                    meta_status.set(f"読み込み済み：{len(tabs)} 個のタブ")
                    fetch_meta_button.configure(state="normal")
                    if state["editor"] is not None:
                        state["editor"].update_cached_tabs(tabs, title=title)
        except queue.Empty:
            pass
        if updated:
            refresh_lists_only()
        poll_after[0] = root.after(80, poll_metadata)

    def fetch_metadata(book, *, force=False):
        if not book or book in state["fetching"]:
            return
        if not force and book in state["tabs_cache"]:
            if state["selected_book"] == book:
                meta_status.set(f"読み込み済み：{len(state['tabs_cache'][book])} 個のタブ")
                fetch_meta_button.configure(state="normal")
            return
        if not force and book in state["failed"]:
            return
        state["fetching"].add(book)
        if state["selected_book"] == book:
            meta_status.set("Googleからファイル名とタブ一覧を読み込んでいます…")
            fetch_meta_button.configure(state="disabled")

        def worker():
            try:
                title, tabs = access_scopes.fetch_book_info(book)
                meta_queue.put((book, title, tabs, None))
            except Exception as exc:
                meta_queue.put((book, "", [], exc))

        threading.Thread(target=worker, daemon=True).start()

    def apply_editor_save(book, payload):
        changes = payload.get("__changes__", {})
        headers, append_ids = payload.get("__scopes__", (None, None))
        disclosure = payload.get("__disclosure__", None)
        auto_disclosure = payload.get("__auto_disclosure__", None)
        try:
            store.update(
                book, changes,
                headers=headers, append_ids=append_ids,
                disclosure=disclosure, auto_disclosure=auto_disclosure,
            )
        except (ValueError, OverflowError, sqlite3.Error):
            messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
            return
        footer_status.set(f"設定を保存しました（{store.book_title(book) or _short_id(book)}）")
        refresh(select_book=book)

    def open_book(book):
        if not book:
            return
        state["selected_book"] = book
        for child in editor_host.winfo_children():
            child.destroy()
        tabs = state["tabs_cache"].get(book)
        title = store.book_title(book)

        def on_tabs(loaded):
            state["tabs_cache"][book] = list(loaded)
            if state["selected_book"] == book:
                meta_status.set(f"読み込み済み：{len(loaded)} 個のタブ")

        editor = permissions.PermissionEditor(
            editor_host, book, store.rules(book),
            store=store, title=title, cached_tabs=tabs,
            on_tabs_loaded=on_tabs,
            on_saved=lambda payload, b=book: apply_editor_save(b, payload),
            embedded=True, confirm_before_save=False, auto_load_scopes=auto_fetch,
        )
        editor.pack(fill="both", expand=True)
        state["editor"] = editor
        fetch_meta_button.configure(state="normal")
        if tabs is not None:
            meta_status.set(f"読み込み済み：{len(tabs)} 個のタブ")
        elif auto_fetch:
            fetch_metadata(book)
        else:
            meta_status.set("ファイル名・タブ情報は未取得です．")

    def render_book_list():
        query = book_filter.get().strip().casefold()
        selected = state["selected_book"]
        book_table.delete(*book_table.get_children())
        visible_ids = []
        for item in state["summaries"]:
            haystack = f"{item['title']} {item['book']} {item['limit']} {item['auto']}".casefold()
            if query and query not in haystack:
                continue
            grants = f"{item['allowed']} / {item['denied']}"
            book_table.insert(
                "", "end", iid=item["book"],
                values=(item["display"], item["limit"], item["auto"], grants),
            )
            visible_ids.append(item["book"])
        if selected and selected in visible_ids:
            book_table.selection_set(selected)
            book_table.see(selected)
        elif visible_ids and selected is None:
            book_table.selection_set(visible_ids[0])
            open_book(visible_ids[0])
        elif not visible_ids and state["selected_book"] is None:
            for child in editor_host.winfo_children():
                child.destroy()
            state["editor"] = None
            ttk.Label(
                editor_host,
                text="登録済みのスプレッドシートはまだありません．\n上の欄にURLまたはIDを貼り付けて登録するか，取得・変更の依頼を実行するとここに表示されます．",
                style="Hint.TLabel", wraplength=480, justify="left",
            ).pack(anchor="nw", pady=16)

    def render_history():
        query = hist_filter.get().strip().casefold()
        cat = hist_status_filter.get()
        titles = store.book_titles()
        hist_table.delete(*hist_table.get_children())
        for idx, (created, book, status_text, ops) in enumerate(state["history_rows"]):
            if cat == "取得・適用" and not any(k in status_text for k in ("取得", "適用", "変更なし")):
                continue
            if cat == "見送り・禁止・停止" and not any(k in status_text for k in ("見送り", "禁止", "停止", "拒否", "保存のみ")):
                continue
            if cat == "未確認・失敗" and not any(k in status_text for k in ("未確認", "失敗", "中止", "確認中")):
                continue
            title = titles.get(book, "")
            haystack = f"{status_text} {ops} {title} {book}".casefold()
            if query and query not in haystack:
                continue
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
            hist_table.insert("", "end", iid=f"h-{idx}", values=(stamp, status_text, ops, title or "—", book))
        open_from_hist.configure(state="disabled")

    def refresh_lists_only():
        try:
            ids = managed_books(store)
            titles = store.book_titles()
            state["summaries"] = [_book_summary(store, b, titles) for b in ids]
            state["history_rows"] = store.history()
        except sqlite3.Error:
            return
        render_book_list()
        render_history()

    def refresh(*, select_book=None):
        try:
            ids = managed_books(store)
            titles = store.book_titles()
            rows = store.history()
            is_paused = store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        state["summaries"] = [_book_summary(store, b, titles) for b in ids]
        state["history_rows"] = rows
        if is_paused:
            banner.configure(style="Warn.TFrame")
            pause_label.configure(style="WarnStrong.TLabel")
            pause_var.set("自動実行は一時停止中です（すべての許可操作に確認画面を表示します．禁止設定は維持されます）")
            pause_button.configure(text="自動実行を再開")
        else:
            banner.configure(style="Card.TFrame")
            pause_label.configure(style="Card.TLabel")
            pause_var.set("自動実行は有効です（許可した操作のみ確認画面なしで実行します）")
            pause_button.configure(text="自動実行を一時停止")

        target = select_book or state["selected_book"]
        if target and target not in ids:
            target = ids[0] if ids else None
        elif not target and ids:
            target = ids[0]
        state["selected_book"] = target
        render_book_list()
        if target:
            open_book(target)
        render_history()

    def on_book_select(_event=None):
        sel = book_table.selection()
        if sel:
            book = sel[0]
            if book != state["selected_book"]:
                open_book(book)

    def add_book(_event=None):
        raw = add_var.get().strip()
        book_id = extract_id(raw)
        if not book_id:
            messagebox.showerror(
                "形式を確認してください",
                "スプレッドシートのURL（/spreadsheets/d/…）またはIDを入力してください．",
                parent=root,
            )
            return
        try:
            store.register_book(book_id)
        except sqlite3.Error:
            messagebox.showerror("登録できません", "保存先を確認してください．", parent=root)
            return
        add_var.set("")
        book_filter.set("")
        state["failed"].discard(book_id)
        footer_status.set(f"対象ファイルを登録しました（{_short_id(book_id)}）")
        refresh(select_book=book_id)
        if auto_fetch:
            fetch_metadata(book_id, force=True)

    def on_hist_select(_event=None):
        sel = hist_table.selection()
        open_from_hist.configure(state="normal" if sel else "disabled")

    def open_selected_history_book(_event=None):
        sel = hist_table.selection()
        if not sel:
            return
        book = hist_table.item(sel[0], "values")[4]
        if not book:
            return
        notebook.select(perm_tab)
        book_filter.set("")
        refresh(select_book=book)

    def toggle_pause():
        try:
            pause = not store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        action = "停止" if pause else "再開"
        if messagebox.askyesno(
            "自動実行の確認",
            f"許可済みの自動実行を{action}しますか？\n人の確認が必要な依頼は引き続き確認画面に表示します．",
            parent=root, default="no",
        ):
            try:
                store.set_paused(pause)
            except sqlite3.Error:
                messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
                return
            refresh()

    book_table.bind("<<TreeviewSelect>>", on_book_select)
    book_filter.trace_add("write", lambda *_: render_book_list())
    add_button.configure(command=add_book)
    add_entry.bind("<Return>", add_book)
    fetch_meta_button.configure(command=lambda: fetch_metadata(state["selected_book"], force=True))

    hist_filter.trace_add("write", lambda *_: render_history())
    hist_status_combo.bind("<<ComboboxSelected>>", lambda _e: render_history())
    hist_table.bind("<<TreeviewSelect>>", on_hist_select)
    hist_table.bind("<Double-1>", open_selected_history_book)
    open_from_hist.configure(command=open_selected_history_book)

    pause_button.configure(command=toggle_pause)
    refresh_button.configure(command=refresh)
    root.bind("<F5>", lambda _e: refresh())

    def _cancel_poll(_event=None):
        if _event is not None and _event.widget is not root:
            return
        if poll_after[0] is not None:
            try:
                root.after_cancel(poll_after[0])
            except tk.TclError:
                pass
            poll_after[0] = None

    def cleanup():
        _cancel_poll()
        root.destroy()

    close_button.configure(command=cleanup)
    root.bind("<Destroy>", _cancel_poll, add="+")
    root.protocol("WM_DELETE_WINDOW", cleanup)
    refresh()
    poll_after[0] = root.after(80, poll_metadata)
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
