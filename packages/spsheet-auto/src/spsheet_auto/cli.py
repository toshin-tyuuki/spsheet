"""Permission-first management UI and CLI entry points for spsheet-auto."""

import argparse
import sqlite3
import sys
import time
import webbrowser

from spsheet_core import access, extract_id, management_reads, require_person, utf8_stdio

from . import dashboard_data
from .dashboard_history import build_history_tab

FOOTER_DEFAULT = ""
# Indexed by "the conflict was an expiry".
UNSAVED_NOTICES = ("編集中に設定が変わったため保存していません．", "期限が切れた許可を含むため保存していません．")


def dashboard(store, *, auto_fetch=True):
    import tkinter as tk
    from tkinter import messagebox, ttk

    from spsheet_core import access_scopes, permissions
    from spsheet_core import review_style as ui
    from spsheet_core.review_style import ThreadWorker

    root = ui.new_root()
    root.title("spsheet  |  許可の管理")
    ui.configure(root)
    # fit_window caps both sizes to the screen, so a small or scaled display still fits.
    ui.fit_window(root, 1120, 720, min_width=900, min_height=640, roomy=True)

    outer = ttk.Frame(root, padding=(16, 8))
    outer.pack(fill="both", expand=True)

    # Bottom bar packed first so buttons remain visible at minimum window size.
    footer = ttk.Frame(outer)
    footer.pack(side="bottom", fill="x", pady=(6, 0))
    ui.divider(outer, side="bottom", pady=(4, 0))

    pause_button = ttk.Button(footer, name="pause_toggle", text="自動実行を一時停止")
    pause_button.pack(side="left")
    refresh_button = ttk.Button(footer, text="最新の状態に更新")
    refresh_button.pack(side="left", padx=(6, 0))
    footer_status = tk.StringVar(root, value=FOOTER_DEFAULT)
    ttk.Label(footer, name="dashboard_status", textvariable=footer_status, style="Hint.TLabel").pack(
        side="left", padx=12
    )
    close_button = ttk.Button(footer, name="dashboard_close", text="閉じる")
    close_button.pack(side="right")

    # Top header & global pause banner
    from . import diagnostics

    top = ttk.Frame(outer)
    top.pack(fill="x", pady=(0, 6))
    ttk.Label(top, text="管理画面", style="Title.TLabel").pack(side="left")
    env_check_button = ttk.Button(top, name="env_check", text="動作環境を確認")
    env_check_button.pack(side="right")
    ui.tooltip(
        env_check_button,
        "作業フォルダ，Python，パッケージ，確認画面，実行前フック，動作モード，履歴DBの版と未解決件数を確認します．"
        "鍵や実シートへの接続は検査しません．",
    )
    env_status = tk.StringVar(root)
    env_status_label = ttk.Label(top, name="env_status", textvariable=env_status, style="Hint.TLabel", padding=(6, 3))
    mode_badge_text, mode_tip_text, mode_ok = diagnostics.runtime_mode_badge(
        hook_issue="開発用の環境です．" if diagnostics.protection.developing() else diagnostics.UNCHECKED,
    )
    mode_state = {"tip": mode_tip_text}
    mode_var = tk.StringVar(root, value=mode_badge_text)
    mode_label = ttk.Label(
        top,
        name="runtime_mode_badge",
        textvariable=mode_var,
        style="Warn.TLabel" if mode_ok is False else "Hint.TLabel",
        padding=(6, 3),
    )
    mode_label.pack(side="right", padx=(0, 8))
    ui.tooltip(mode_label, lambda: mode_state["tip"])

    banner = ttk.Frame(outer, style="Card.TFrame", padding=(10, 4))
    banner.pack(fill="x", pady=(0, 6))
    pause_var = tk.StringVar(root)
    pause_label = ttk.Label(banner, textvariable=pause_var, style="Card.TLabel")
    pause_label.pack(side="left", fill="x", expand=True)

    notebook = ttk.Notebook(outer, name="dashboard_tabs")
    notebook.pack(fill="both", expand=True)
    from tkinter import filedialog

    from spsheet_core import projects

    names_tab = ttk.Frame(notebook, name="tab_names", padding=16)
    names_notice = ttk.Label(
        names_tab,
        text="書き出した仮名生成ファイル（JSON）を渡した相手は，同じ仮名を作れます．"
        "元の値から仮名を照合できるため，信頼できる相手とだけ共有してください．",
        wraplength=ui.px(names_tab, 800),
        style="Hint.TLabel",
        justify="left",
    )
    names_notice.pack(anchor="w", pady=(0, 10))
    ui.wrap_to(names_notice, names_tab, 32)
    project_name = tk.StringVar(root)
    project_row = ttk.Frame(names_tab)
    project_row.pack(fill="x")
    ttk.Label(project_row, text="案件").pack(side="left")
    project_box = ttk.Combobox(project_row, name="pseudonym_project", textvariable=project_name, state="readonly")
    project_box.pack(side="left", fill="x", expand=True, padx=8)
    pseudonym_status_var = tk.StringVar(root, value="案件を選んでください．")
    pseudonym_status = ttk.Label(
        names_tab,
        name="pseudonym_status",
        textvariable=pseudonym_status_var,
        style="Hint.TLabel",
        wraplength=ui.px(names_tab, 800),
        justify="left",
    )
    pseudonym_status.pack(anchor="w", pady=(8, 0))
    ui.wrap_to(pseudonym_status, names_tab, 32)

    def refresh_pseudonym_status(*_args):
        selected = project_name.get()
        if not project_box.cget("values"):
            pseudonym_status_var.set(
                "案件がありません．先にAIに案件の作成を依頼してから「一覧を更新」を押してください．"
            )
            export_names_button.configure(state="disabled")
            import_names_button.configure(state="disabled")
            return
        info = dashboard_data.project_pseudonym_status(selected)
        pseudonym_status_var.set(info["message"])
        export_names_button.configure(state="normal" if info["state"] == "present" else "disabled")
        import_names_button.configure(state="normal" if selected else "disabled")

    def refresh_project_list():
        names = [name for name, _last in projects.list_projects()]
        current = project_name.get()
        project_box.configure(values=names)
        if current in names:
            project_name.set(current)
        elif names:
            project_name.set(names[0])
        else:
            project_name.set("")
        refresh_pseudonym_status()

    refresh_projects_button = ttk.Button(
        project_row,
        name="pseudonym_refresh",
        text="一覧を更新",
        command=refresh_project_list,
    )
    refresh_projects_button.pack(side="right")

    def export_names():
        selected = project_name.get()
        if not selected:
            return
        path = filedialog.asksaveasfilename(
            parent=root, title="仮名生成情報を保存", defaultextension=".json", filetypes=[("JSON", "*.json")]
        )
        if path:
            try:
                info = dashboard_data.save_project_pseudonyms(selected, path)
            except FileExistsError:
                messagebox.showerror(
                    "保存できません", "同名のファイルがあります．別の名前を指定してください．", parent=root
                )
            except (OSError, ValueError) as exc:
                messagebox.showerror("保存できません", str(exc), parent=root)
            else:
                messagebox.showinfo(
                    "書き出しました",
                    f"案件「{info['project']}」の仮名生成情報を書き出しました．\n"
                    f"仮名の索引：{info['entries']}件（{info['slots']}分類）\n"
                    f"ファイルサイズ：{info['bytes']:,}バイト",
                    parent=root,
                )

    def import_names():
        selected = project_name.get()
        if not selected:
            return
        path = filedialog.askopenfilename(parent=root, title="仮名生成情報を選択", filetypes=[("JSON", "*.json")])
        if path:
            try:
                max_bytes = 16 * 1024 * 1024
                with open(path, "rb") as stream:
                    raw = stream.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError("ファイルが大きすぎます（上限16MB）．")
                info = dashboard_data.import_project_pseudonyms_summary(selected, raw)
            except (OSError, ValueError) as exc:
                messagebox.showerror("取り込めません", str(exc), parent=root)
            else:
                refresh_pseudonym_status()
                messagebox.showinfo(
                    "取り込みました",
                    f"案件「{info['project']}」に{info['mode_label']}しました．\n"
                    f"ファイル内の仮名索引：{info['file_entries']}件（{info['file_slots']}分類）／"
                    f"{info['bytes']:,}バイト\n"
                    f"取り込み後の合計：{info['total_entries']}件（{info['total_slots']}分類）",
                    parent=root,
                )

    actions = ttk.Frame(names_tab)
    actions.pack(anchor="w", pady=10)
    export_names_button = ttk.Button(actions, text="ファイルに書き出す", command=export_names, state="disabled")
    export_names_button.pack(side="left")
    import_names_button = ttk.Button(actions, text="ファイルから取り込む", command=import_names, state="disabled")
    import_names_button.pack(side="left", padx=8)
    ui.tooltip(
        export_names_button,
        "選択した案件の仮名生成情報を新しいJSONファイルに保存します．同名ファイルは上書きしません．",
    )
    ui.tooltip(
        import_names_button, "受け取った仮名生成情報（上限16MB）を取り込みます．別の情報がある案件は上書きできません．"
    )
    project_name.trace_add("write", refresh_pseudonym_status)

    # --- Tab 1: Permissions & Disclosure (primary view) ---
    perm_tab = ttk.Frame(notebook, name="tab_permissions", padding=(0, 8, 0, 0))
    notebook.add(perm_tab, text="  許可の管理  ")

    # Add / register bar
    add_bar = ttk.Frame(perm_tab)
    add_bar.pack(fill="x", pady=(0, 6))
    ttk.Label(add_bar, text="対象ファイルを追加", style="Strong.TLabel").pack(side="left")
    add_var = tk.StringVar(root)
    add_entry = ttk.Entry(add_bar, name="add_entry", textvariable=add_var)
    add_entry.pack(side="left", fill="x", expand=True, padx=(8, 6))
    add_button = ttk.Button(add_bar, name="add_book", text="追加して開く")
    add_button.pack(side="left")
    add_tip = "スプレッドシートのURL（/spreadsheets/d/…）またはIDを貼り付けてEnterか「追加して開く」を押します．"
    ui.tooltip(add_entry, add_tip)
    ui.tooltip(add_button, add_tip)

    paned = ttk.Frame(perm_tab)
    paned.pack(fill="both", expand=True)

    # Left pane: registered spreadsheets list
    left = ttk.Frame(paned, padding=(0, 0, 12, 0))
    filter_row = ttk.Frame(left)
    filter_row.pack(fill="x", pady=(0, 4))
    ttk.Label(filter_row, text="絞り込み", style="Hint.TLabel").pack(side="left")
    book_filter = tk.StringVar(root)
    ttk.Entry(filter_row, name="book_filter", textvariable=book_filter).pack(
        side="left", fill="x", expand=True, padx=(6, 0)
    )

    book_table = ui.treeview(
        left,
        (
            ("target", "ファイル名 / ID", 150, True),
            ("structure", "構造の取得", 96, False),
            ("grants", "許可・禁止の数", 108, False),
        ),
        height=2,
        minwidth=44,
        name="book_table",
        wrap=True,
    )

    # Right pane: inline permission editor for the selected spreadsheet
    right = ttk.Frame(paned, padding=(12, 0, 0, 0))
    meta_bar = ttk.Frame(right)
    meta_bar.pack(fill="x", pady=(0, 4))
    meta_status = tk.StringVar(root, value="左の一覧から対象ファイルを選ぶか，上でURL・IDを追加してください．")
    meta_label = ttk.Label(meta_bar, textvariable=meta_status, style="Hint.TLabel", wraplength=ui.px(meta_bar, 520))
    meta_label.pack(fill="x")
    meta_actions = ttk.Frame(meta_bar)
    meta_actions.pack(fill="x", pady=(4, 0))
    fetch_meta_button = ttk.Button(meta_actions, name="refetch_book", text="名前・タブを再取得", state="disabled")
    fetch_meta_button.pack(side="right")

    def copy_book_of_editor():
        if state["selected_book"] and ui.copy_text(root, state["selected_book"]):
            meta_status.set("スプレッドシートIDをコピーしました．")

    def open_book_of_editor():
        book = state["selected_book"]
        if dashboard_data.is_spreadsheet(book):
            webbrowser.open(f"https://docs.google.com/spreadsheets/d/{book}/edit")

    veto_from_files = ttk.Button(meta_actions, text="このファイルの却下")
    veto_from_files.pack(side="right", padx=(0, 6))
    ui.tooltip(veto_from_files, "却下した取得や変更案を確認・解除します．")
    ui.tooltip(fetch_meta_button, "Googleからファイル名とタブ一覧を読み込み直します（セル値は取得しません）．")
    open_book_button = ttk.Button(
        meta_actions, name="open_book_sheet", text="シートを開く", command=open_book_of_editor
    )
    open_book_button.pack(side="right", padx=(0, 6))
    copy_id_button = ttk.Button(meta_actions, name="copy_book_id", text="IDをコピー", command=copy_book_of_editor)
    copy_id_button.pack(side="right", padx=(0, 6))

    editor_host = ttk.Frame(right)
    editor_host.pack(fill="both", expand=True)
    # Tk's ttk.PanedWindow orientation is immutable. Keep both drafts alive on resize.
    compact_panes = None

    def sync_meta_wrap(_event=None):
        avail = meta_bar.winfo_width()
        if avail <= 1:
            return
        if compact_panes:
            avail -= meta_actions.winfo_reqwidth() + 12
        meta_label.configure(wraplength=max(160, avail - 4))

    meta_bar.bind("<Configure>", sync_meta_wrap, add="+")

    def fit_management_panes(event):
        nonlocal compact_panes
        compact = event.width < ui.px(paned, 960)
        if compact == compact_panes:
            return
        compact_panes = compact
        left.configure(padding=(0, 0, 0, 4) if compact else (0, 0, 12, 0))
        right.configure(padding=(0, 4, 0, 0) if compact else (12, 0, 0, 0))
        meta_label.pack_forget()
        meta_actions.pack_forget()
        if compact:
            # Put status and file actions on one row so the editor pane stays tall enough at 900x640.
            meta_actions.pack(side="right")
            meta_label.pack(side="left", fill="x", expand=True, padx=(0, 8))
        else:
            meta_label.pack(fill="x")
            meta_actions.pack(fill="x", pady=(4, 0))
        paned.columnconfigure(0, weight=1 if compact else 2, uniform="" if compact else "cols")
        paned.columnconfigure(1, weight=0 if compact else 3, uniform="" if compact else "cols")
        paned.rowconfigure(0, weight=1, minsize=ui.px(paned, 124) if compact else 0, uniform="")
        paned.rowconfigure(1, weight=2 if compact else 0, minsize=ui.px(paned, 200) if compact else 0, uniform="")
        left.grid(row=0, column=0, sticky="nsew")
        right.grid(row=int(compact), column=int(not compact), sticky="nsew")
        sync_meta_wrap()

    paned.bind("<Configure>", fit_management_panes, add="+")

    # --- Tab 2: Execution History (independent view) ---
    hist_tab = ttk.Frame(notebook, name="tab_history", padding=(0, 8, 0, 0))
    notebook.add(hist_tab, text="  依頼の記録  ")
    notebook.add(names_tab, text="  仮名の共有  ")

    def open_permissions(book):
        notebook.select(perm_tab)
        book_filter.set("")
        refresh(select_book=book)

    history = build_history_tab(
        root,
        hist_tab,
        store,
        footer_status=footer_status,
        manage_vetoes=lambda: manage_vetoes(),
        open_permissions=open_permissions,
    )
    state = {"selected_book": None, "switching_book": False, "editor": None, "summaries": []}
    tabs_cache, fetching, failed = {}, set(), set()
    meta_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    env_worker = ThreadWorker(root, interval_ms=80)

    def fetch_metadata(book, *, force=False):
        if not dashboard_data.is_spreadsheet(book) or book in fetching:
            return
        if not force and book in tabs_cache:
            if state["selected_book"] == book:
                meta_status.set(f"{len(tabs_cache[book])}個のタブを読み込みました．")
                fetch_meta_button.configure(state="normal")
            return
        if not force and book in failed:
            return
        fetching.add(book)
        if state["selected_book"] == book:
            meta_status.set("Googleからファイル名とタブ一覧を読み込んでいます…")
            fetch_meta_button.configure(state="disabled")

        def done(result, error):
            fetching.discard(book)
            if error is not None:
                title, tabs = "", None
            else:
                title, tabs = result
            if tabs is None:
                failed.add(book)
                if state["selected_book"] == book:
                    meta_status.set(
                        "ファイル名・タブの取得に失敗しました．接続と共有権限を確認して再取得してください．"
                    )
                    fetch_meta_button.configure(state="normal")
                return
            failed.discard(book)
            tabs_cache[book] = tabs
            if title:
                try:
                    store.set_book_title(book, title)
                except sqlite3.Error:
                    pass
            if state["selected_book"] == book:
                meta_status.set(f"{len(tabs)}個のタブを読み込みました．")
                fetch_meta_button.configure(state="normal")
                if state["editor"] is not None:
                    state["editor"].update_cached_tabs(tabs, title=title)
            refresh_lists_only()

        meta_worker.submit(lambda: access_scopes.fetch_book_info(book), done)

    def apply_editor_save(book, payload):
        try:
            title = store.book_title(book)
            result = store.apply_draft(book, payload)
        except ValueError, OverflowError, sqlite3.Error:
            messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
            return False
        editor = state["editor"]
        if isinstance(result, (access.PolicyConflict, access.PolicyExpired)):
            expired = isinstance(result, access.PolicyExpired)
            if editor is not None and editor.book == book:
                editor.show_conflict(result.current, expired=expired)
            footer_status.set(UNSAVED_NOTICES[expired])
            return False
        footer_status.set(f"設定を保存しました（{title or dashboard_data._short_id(book)}）")
        if editor is not None and editor.book == book:
            editor.reset_draft()
            editor.status_var.set("変更を保存しました．")
        refresh_lists_only()
        return True

    def clear_unsaved_notice():
        # A discarded draft leaves nothing unsaved; keep other notices such as a successful save.
        if footer_status.get() in UNSAVED_NOTICES:
            footer_status.set(FOOTER_DEFAULT)

    def ask_draft_action(reason):
        dialog = ui.modal_dialog(root, name="unsaved_dialog", title="未保存の変更")
        dialog.resizable(False, False)
        ui.fit_window(dialog, 480, 180, min_width=440, min_height=160)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text=f"権限設定に未保存の変更があります．\n{reason}の前に，変更を保存するか破棄してください．",
            justify="left",
        ).pack(anchor="w", fill="x", expand=True)
        # Closing the dialog in any way keeps the draft and returns to editing.
        result = ["continue"]

        def choose(value):
            result.__setitem__(0, value)
            dialog.destroy()

        _buttons_row, buttons = ui.button_row(
            body,
            (
                {
                    "key": "back",
                    "text": "編集に戻る",
                    "command": lambda: choose("continue"),
                    "style": "TButton",
                    "pack": {"side": "left", "padx": (0, 0)},
                },
                {
                    "key": "save",
                    "text": "保存",
                    "command": lambda: choose("save"),
                    "style": "Primary.TButton",
                    "pack": {"side": "right", "padx": (6, 0)},
                },
                {
                    "key": "discard",
                    "text": "変更を破棄",
                    "command": lambda: choose("discard"),
                    "style": "TButton",
                    "pack": {"side": "right", "padx": (6, 0)},
                },
            ),
            side="bottom",
            fill="x",
            pady=(14, 0),
        )
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), guard_modal_child=True, focus=buttons["back"])
        dialog.wait_window()
        return result[0]

    def resolve_editor_draft(reason):
        editor = state["editor"]
        if editor is None or not editor.is_dirty():
            return True
        choice = ask_draft_action(reason)
        if choice == "continue":
            return False
        if choice == "save":
            return editor.save() is not False
        editor.reset_draft()
        return True

    def open_book(book, *, force=False):
        if not book:
            return
        if state["switching_book"]:
            return
        editor = state["editor"]
        if not force and editor is not None and editor.book != book and editor.is_dirty():
            state["switching_book"] = True
            try:
                if not resolve_editor_draft("対象ファイルの切り替え"):
                    if state["selected_book"]:
                        book_table.selection_set(state["selected_book"])
                    return
            finally:
                state["switching_book"] = False
        state["selected_book"] = book
        if book in book_table.get_children(""):
            book_table.selection_set(book)
            book_table.see(book)
        for child in editor_host.winfo_children():
            child.destroy()
        tabs = tabs_cache.get(book)
        # A standalone script has no file name, tabs or URL, so nothing here may ask Google about its key.
        openable = dashboard_data.is_spreadsheet(book)
        for button in (open_book_button, copy_id_button):
            button.configure(state="normal" if openable else "disabled")

        def on_tabs(loaded):
            tabs_cache[book] = list(loaded)
            if state["selected_book"] == book:
                meta_status.set(f"{len(loaded)}個のタブを読み込みました．")

        editor = permissions.PermissionEditor(
            editor_host,
            book,
            {},
            store=store,
            cached_tabs=tabs,
            on_tabs_loaded=on_tabs,
            on_saved=lambda payload, b=book: apply_editor_save(b, payload),
            on_reset=clear_unsaved_notice,
            embedded=True,
            confirm_before_save=False,
            auto_load_scopes=auto_fetch and openable,
        )
        editor.pack(fill="both", expand=True)
        state["editor"] = editor
        fetch_meta_button.configure(state="normal" if openable else "disabled")
        if not openable:
            meta_status.set("独立型スクリプトです．ファイル名・タブの取得やシートを開く操作はありません．")
            pending = [editor]
            while pending:
                widget = pending.pop()
                pending.extend(widget.winfo_children())
                if widget.winfo_name() == "edit_scopes":
                    widget.state(["disabled"])
        elif tabs is not None:
            meta_status.set(f"{len(tabs)}個のタブを読み込みました．")
        elif auto_fetch:
            fetch_metadata(book)
        else:
            meta_status.set("ファイル名・タブ情報は未取得です．")

    def render_book_list():
        selected = state["selected_book"]
        book_table.delete(*book_table.get_children())
        visible_ids = []
        for item in state["summaries"]:
            if not dashboard_data.book_matches(item, book_filter.get()):
                continue
            book_table.insert(
                "",
                "end",
                iid=item["book"],
                values=(item["display"], item["structure"], item["grants"]),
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
                text="登録済みのスプレッドシートはありません．\n上の欄にURLかIDを入力して「追加して開く」を押してください．",
                style="Hint.TLabel",
                wraplength=ui.px(editor_host, 480),
                justify="left",
            ).pack(anchor="nw", pady=16)

    def refresh_lists_only():
        try:
            snapshot = management_reads.overview(store)
            state["summaries"] = [
                dashboard_data._summary_from_snapshot(book, snapshot.titles.get(book, ""), snapshot.policies[book])
                for book in snapshot.books
            ]
        except sqlite3.Error:
            footer_status.set("一覧を更新できませんでした．前回の内容を表示しています．")
            return
        render_book_list()
        history.update_titles(snapshot.titles)

    def refresh(*, select_book=None):
        if not resolve_editor_draft("最新の状態への更新"):
            return
        try:
            snapshot = management_reads.overview(store)
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        ids, titles, is_paused = snapshot.books, snapshot.titles, snapshot.paused
        state["summaries"] = [
            dashboard_data._summary_from_snapshot(book, titles.get(book, ""), snapshot.policies[book]) for book in ids
        ]
        banner_text, pause_text = dashboard_data.pause_banner_text(is_paused)
        if is_paused:
            banner.configure(style="Warn.TFrame")
            pause_label.configure(style="WarnStrong.TLabel")
        else:
            banner.configure(style="Card.TFrame")
            pause_label.configure(style="Card.TLabel")
        pause_var.set(banner_text)
        pause_button.configure(text=pause_text)

        target = select_book or state["selected_book"]
        if target not in ids:
            target = ids[0] if ids else None
        state["selected_book"] = target
        render_book_list()
        if target:
            open_book(target, force=True)
        history.load(reset=True, titles=titles)
        refresh_project_list()

    def on_book_select(_event=None):
        if state["switching_book"]:
            return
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
        failed.discard(book_id)
        footer_status.set(f"対象ファイルを登録しました（{dashboard_data._short_id(book_id)}）")
        refresh(select_book=book_id)
        if auto_fetch:
            fetch_metadata(book_id, force=True)

    def manage_vetoes():
        # From the permissions tab the selected file is used; from history, the selected row's file.
        if notebook.select() == str(hist_tab):
            book = history.selected_book()
        else:
            book = state["selected_book"]
        if not book:
            return
        try:
            vetoes = store.list_vetoes(book)
            labels = store.veto_labels(book)
        except sqlite3.Error, ValueError:
            messagebox.showerror("却下の記録を読み込めません", "履歴DBを確認してください．", parent=root)
            return
        if not vetoes:
            messagebox.showinfo("却下の解除", "このファイルに解除できる却下はありません．", parent=root)
            return
        title = store.book_title(book)
        book_label = f"{title}（{book}）" if title else book
        dialog = ui.modal_dialog(root, name="veto_dialog", title="却下の解除")
        ui.fit_window(dialog, 560, 360, min_width=440, min_height=260)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ui.button_row(
            body,
            (
                {"text": "閉じる", "command": dialog.destroy, "pack": {"side": "right"}},
                {
                    "key": "restore",
                    "text": "選択した却下を解除",
                    "command": lambda: restore(),
                    "pack": {"side": "right", "padx": (0, 6)},
                },
            ),
            side="bottom",
            fill="x",
            pady=(10, 0),
        )
        ui.divider(body, side="bottom", pady=(10, 0))
        hint_label = ttk.Label(
            body,
            text=f"対象　{book_label}\n解除すると，同じ内容の取得や変更案を次回から再確認できます．\n項目を選び，対象を確かめてください．",
            style="Hint.TLabel",
            justify="left",
            wraplength=ui.px(body, 520),
        )
        hint_label.pack(anchor="w", fill="x", pady=(0, 8))
        ui.wrap_to(hint_label, body, 32)
        tree = ui.treeview(
            body,
            (
                ("digest", "却下した項目", 350, True),
                ("created", "日時", 140, False),
            ),
            scroll="y",
            wrap=True,
            pack_side="left",
        )
        for digest, created in vetoes:
            tree.insert(
                "",
                "end",
                iid=digest,
                values=(
                    labels.get(digest, f"記録なし（{digest[:12]}）"),
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(created)),
                ),
            )

        def restore():
            selected = tree.selection()
            if not selected:
                return
            digest = selected[0]
            is_read = digest.startswith("read:")
            after = "解除後に再送された変更案は，今の許可に従って扱います．「許可」の操作は確認なしで適用されることがあります．"
            done = "再送された変更案は，今の許可に従って扱います．"
            if is_read:
                # A permission stored beside the rejection takes effect again.
                mode = store.mode(book, digest.removeprefix("read:"))
                after = {
                    "許可": "このファイルは取得を「許可」しています．解除後は，再依頼されると確認なしで取得されます．",
                    "禁止": "このファイルは取得を「禁止」しています．解除後も，再依頼は止まります．",
                }.get(mode, "解除後は人の確認を経て再依頼できます．")
                done = {"許可": "取得は確認なしで行われます．", "禁止": "取得は禁止のままです．"}.get(
                    mode, "取得は人の確認が必要です．"
                )
            if not messagebox.askyesno(
                "却下を解除",
                f"この却下を解除しますか？\n対象：{book_label}\n{labels.get(digest, digest)}\n\n{after}",
                parent=dialog,
                default="no",
            ):
                return
            try:
                with access.exclusive(access.home()):
                    restored = store.restore_veto(book, digest)
            except access.Busy:
                messagebox.showerror(
                    "解除できません", "別の依頼を処理中です．終了後に再度お試しください．", parent=dialog
                )
                return
            except OSError, sqlite3.Error, ValueError:
                messagebox.showerror("解除できません", "実行ロックと履歴DBを確認してください．", parent=dialog)
                return
            if restored:
                tree.delete(digest)
                history.load(reset=True)
                footer_status.set("却下を解除しました．" + done)
            else:
                messagebox.showinfo(
                    "解除されていません", "却下の状態が変わったため，一覧を更新してください．", parent=dialog
                )

        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), guard_modal_child=True, focus=dialog)

    def check_environment():
        env_check_button.configure(state="disabled")
        footer_status.set("動作環境を確認しています…")
        # This window is what the screen check looks for, and Tk must not be touched off this thread.
        env_worker.submit(lambda: list(diagnostics.checks(gui_ok=True)), show_environment)

    def show_environment(rows, error):
        env_check_button.configure(state="normal")
        if error is not None:
            env_status.set("環境: 確認失敗")
            env_status_label.configure(style="Warn.TLabel")
            if not env_status_label.winfo_manager():
                env_status_label.pack(side="right", padx=(0, 8))
            footer_status.set("動作環境を確認できませんでした．")
            messagebox.showerror(
                "動作環境の確認",
                "動作環境を確認できませんでした．\n作業フォルダと実行環境を確認して再試行してください．",
                parent=root,
            )
            return
        badge, report, all_ok = dashboard_data.environment_check_summary(rows)
        hook_row = next((row for row in rows if row[0] == "実行前フックの保護対象"), None)
        if hook_row is not None:
            mode_badge, mode_tip, mode_is_ok = diagnostics.runtime_mode_badge(
                hook_issue=None if hook_row[1] else hook_row[2],
            )
            mode_var.set(mode_badge)
            mode_state["tip"] = mode_tip
            mode_label.configure(style="Warn.TLabel" if mode_is_ok is False else "Hint.TLabel")
        env_status.set(badge)
        env_status_label.configure(style="Ok.TLabel" if all_ok else "Warn.TLabel")
        if not env_status_label.winfo_manager():
            env_status_label.pack(side="right", padx=(0, 8))
        if all_ok:
            footer_status.set("動作環境を確認しました．すべてOKです．")
        elif rows:
            failed = sum(1 for _, ok, _ in rows if not ok)
            footer_status.set(f"動作環境を確認しました．要対応が {failed}件あります．")
        else:
            footer_status.set("動作環境の確認項目を取得できませんでした．")
        messagebox.showinfo("動作環境の確認", report, parent=root)

    def toggle_pause():
        if not resolve_editor_draft("自動実行の一時停止・再開"):
            return
        try:
            pause = not store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        action = "停止" if pause else "再開"
        if messagebox.askyesno(
            "自動実行の確認",
            f"自動実行を{action}しますか？\n人の確認が必要な依頼は引き続き確認画面に表示します．",
            parent=root,
            default="no",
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

    veto_from_files.configure(command=manage_vetoes)

    def on_tab_changed(_event=None):
        if notebook.select() == str(names_tab):
            refresh_project_list()

    notebook.bind("<<NotebookTabChanged>>", on_tab_changed, add="+")
    env_check_button.configure(command=check_environment)
    pause_button.configure(command=toggle_pause)
    refresh_button.configure(command=refresh)
    from spsheet_core.task_shell import modal_child_open

    root.bind("<F5>", lambda _e: None if modal_child_open(root) else refresh())

    def cleanup():
        if not resolve_editor_draft("管理画面の終了"):
            return
        history.cancel_search()
        root.destroy()

    close_button.configure(command=cleanup)
    root.protocol("WM_DELETE_WINDOW", cleanup)
    refresh()
    root.mainloop()
    return 0


def main(argv=None):
    utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="spsheet-auto", description="依頼を受信し，許可を管理します．動作環境も確認できます．"
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="<コマンド>")
    commands.add_parser("manage", help="許可と履歴を管理します．人が実行します．")
    commands.add_parser("start", help="受信を開始します．人が実行します．")
    commands.add_parser("check", help="実行環境を確認します．")
    commands.add_parser("check-receiver", help="受信側との通信を確認します．")
    from . import inventory, inventory_results, inventory_share

    inventory_parser = commands.add_parser(
        "inventory", help="人のGoogleログインでDriveを棚卸しし，非公開フォルダに保存します．人が実行します．"
    )
    inventory.add_arguments(inventory_parser)
    results_parser = commands.add_parser(
        "inventory-results", help="保存した棚卸し結果を一覧・要約・検索します．人が実行します．"
    )
    inventory_results.add_arguments(results_parser)
    share_parser = commands.add_parser(
        "inventory-share", help="フォルダを指定した棚卸しの結果を確認し，案件に共有します．人が実行します．"
    )
    inventory_share.add_arguments(share_parser)
    args = parser.parse_args(argv)
    if args.command in ("manage", "start"):
        require_person()
    if args.command == "start":
        from .server import start

        return start()
    if args.command == "check":
        from .diagnostics import main as check

        return check()
    if args.command == "inventory":
        tail = list(sys.argv[1:] if argv is None else argv)[1:]
        return inventory.run(args, interactive=not tail and inventory._stdin_isatty())
    if args.command == "inventory-results":
        return inventory_results.run(args)
    if args.command == "inventory-share":
        return inventory_share.run(args)

    from spsheet_core import receiver

    if args.command == "check-receiver":
        return receiver.check_receiver()
    if receiver.enabled():
        print("許可と履歴は受信側の端末で管理してください．", file=sys.stderr)
        return 1
    from spsheet_write.engine import Store as WriteStore

    return access.run(dashboard, store_class=WriteStore, manage=True)


if __name__ == "__main__":
    raise SystemExit(main())
