"""Permission-first management UI and CLI entry points for spsheet-auto."""

import argparse
import sqlite3
import sys
import time
import webbrowser
from pathlib import Path

from spsheet_core import access, extract_id, management_reads, require_person, utf8_stdio

from . import dashboard_data


class _ActiveTkProbe:
    """Check that the active Tk root responds without creating a second Tk root."""

    def __init__(self, root):
        self._root = root

    def Tk(self):
        return self

    def withdraw(self):
        if not self._root.winfo_exists():
            raise RuntimeError("window closed")

    def update_idletasks(self):
        self._root.update_idletasks()

    def destroy(self):
        pass


def run_local_environment_checks(root=None, *, checks_fn=None):
    """Run existing local environment checks without spawning a nested Tk root."""
    if checks_fn is None:
        from . import diagnostics

        checks_fn = diagnostics.checks
    kwargs = {"tk": _ActiveTkProbe(root)} if root is not None else {}
    return checks_fn(**kwargs)


FOOTER_DEFAULT = ""
# Indexed by "the conflict was an expiry".
UNSAVED_NOTICES = ("編集中に設定が変わったため保存していません．", "期限が切れた許可を含むため保存していません．")


def dashboard(store, *, auto_fetch=True):
    import tkinter as tk
    from tkinter import messagebox, ttk

    from spsheet_core import access_scopes, permissions
    from spsheet_core import review_style as ui
    from spsheet_core.review_style import ThreadWorker

    root = tk.Tk()
    root.title("spsheet  |  許可の管理")
    ui.configure(root)
    # fit_window caps both sizes to the screen, so a small or scaled display still fits.
    ui.fit_window(root, 1120, 720, min_width=900, min_height=640)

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
    ttk.Label(top, text="許可の管理", style="Title.TLabel").pack(side="left")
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
        hook_issue="開発用の環境です．" if diagnostics.protection.developing() else None,
    )
    mode_state = {"tip": mode_tip_text}
    mode_var = tk.StringVar(root, value=mode_badge_text)
    mode_label = ttk.Label(
        top,
        name="runtime_mode_badge",
        textvariable=mode_var,
        style="Hint.TLabel" if mode_ok else "Warn.TLabel",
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
        wraplength=800,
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
        wraplength=800,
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
    meta_label = ttk.Label(meta_bar, textvariable=meta_status, style="Hint.TLabel", wraplength=520)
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
        if book and not book.startswith(dashboard_data.STANDALONE_GAS):
            webbrowser.open(f"https://docs.google.com/spreadsheets/d/{book}/edit")

    veto_from_files = ttk.Button(meta_actions, text="このファイルの却下")
    veto_from_files.pack(side="right", padx=(0, 6))
    ui.tooltip(veto_from_files, "却下した取得や変更案を確認・解除します．")
    ui.tooltip(fetch_meta_button, "Googleからファイル名とタブ一覧を読み込み直します（セル値は取得しません）．")
    ttk.Button(meta_actions, text="シートを開く", command=open_book_of_editor).pack(side="right", padx=(0, 6))
    ttk.Button(meta_actions, text="IDをコピー", command=copy_book_of_editor).pack(side="right", padx=(0, 6))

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
        compact = event.width < 960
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
        paned.rowconfigure(0, weight=1, minsize=124 if compact else 0, uniform="")
        paned.rowconfigure(1, weight=2 if compact else 0, minsize=200 if compact else 0, uniform="")
        left.grid(row=0, column=0, sticky="nsew")
        right.grid(row=int(compact), column=int(not compact), sticky="nsew")
        sync_meta_wrap()

    paned.bind("<Configure>", fit_management_panes, add="+")

    # --- Tab 2: Execution History (independent view) ---
    hist_tab = ttk.Frame(notebook, name="tab_history", padding=(0, 8, 0, 0))
    notebook.add(hist_tab, text="  依頼の記録  ")
    notebook.add(names_tab, text="  仮名の共有  ")

    hist_bar = ttk.Frame(hist_tab)
    hist_bar.pack(fill="x", pady=(0, 6))
    hist_search_label = ttk.Label(hist_bar, text="検索", style="Hint.TLabel")
    hist_search_label.pack(side="left")
    hist_filter = tk.StringVar(root)
    hist_filter_entry = ttk.Entry(hist_bar, name="history_filter", textvariable=hist_filter, width=28)
    hist_filter_entry.pack(side="left", padx=(6, 10))
    search_tip = (
        "ファイル名・ID・状態・種類・番号の一部で部分一致検索します．\n"
        "完全な番号（依頼番号・履歴ID・提案参照）を入力すると完全一致で検索します．"
    )
    ui.tooltip(hist_search_label, search_tip)
    ui.tooltip(hist_filter_entry, search_tip)
    hist_status_row = ttk.Frame(hist_tab)
    hist_status_row.pack(fill="x", pady=(0, 6))
    ttk.Label(hist_status_row, text="結果", style="Hint.TLabel").pack(side="left")
    hist_status_filter = tk.StringVar(root, value="すべて")
    hist_status_group, hist_status_buttons = ui.segmented_choice(
        hist_status_row,
        hist_status_filter,
        tuple(dashboard_data.HISTORY_FILTERS),
        command=lambda: load_history_page(reset=True),
        name="hist_status_filter",
    )
    hist_status_group.pack(side="left", padx=(6, 0))
    ui.tooltip(hist_status_buttons["結果不明"], "送信中・結果不明・履歴未確定・共有の結果不明を表示します．")
    ui.tooltip(hist_status_buttons["見送り・禁止・停止"], "送信拒否・適用前の停止・見送り・却下を表示します．")
    hist_actions = ttk.Frame(hist_tab)
    hist_actions.pack(fill="x", pady=(0, 8))
    hist_refs = ttk.Frame(hist_actions)
    hist_refs.pack(fill="x")
    hist_recovery = ttk.Frame(hist_actions)
    hist_recovery.pack(fill="x", pady=(6, 0))
    history_more = ttk.Button(hist_bar, text="さらに読み込む")
    history_more.pack(side="right", padx=(6, 0))
    copy_diagnostic = ttk.Button(hist_bar, name="copy_diagnostic", text="診断情報をコピー")
    copy_diagnostic.pack(side="right", padx=(6, 0))
    ui.tooltip(
        copy_diagnostic,
        "spsheetの版，OS，結論，開発者向けの記録コードをコピーします．"
        "履歴と照合するための番号を含みます．シートID・本文・ローカルパスは含めません．",
    )
    attempt_details = ttk.Button(hist_refs, name="attempt_details", text="依頼の詳細", state="disabled")
    attempt_details.pack(side="left")
    open_from_hist = ttk.Button(
        hist_refs, name="open_history_book", text="選択したファイルの権限を開く", state="disabled"
    )
    open_from_hist.pack(side="left", padx=(6, 0))
    open_sheet = ttk.Button(hist_refs, name="open_history_sheet", text="シートを開く", state="disabled")
    open_sheet.pack(side="left", padx=(6, 0))
    ui.tooltip(open_sheet, "対象のシートをブラウザで開きます（独立型スクリプトでは使えません）．")
    copy_reference = ttk.Button(hist_refs, name="copy_reference_button", text="番号をコピー", state="disabled")
    copy_reference.pack(side="right")
    copy_book_id = ttk.Button(hist_refs, name="copy_history_book_id", text="IDをコピー", state="disabled")
    copy_book_id.pack(side="right", padx=(0, 6))
    ui.tooltip(copy_book_id, "スプレッドシートIDをコピーします．")
    ttk.Label(hist_recovery, text="復旧・照合", style="Hint.TLabel").pack(side="left", padx=(0, 8))
    review_again = ttk.Button(hist_recovery, name="review_again", text="変更案を人が再確認", state="disabled")
    review_again.pack(side="left")
    ui.tooltip(review_again, "未送信の変更案を確認画面で開き直します．適用済みや結果不明の行では使えません．")
    compare_result = ttk.Button(hist_recovery, text="現在値と提案を照合", state="disabled")
    compare_result.pack(side="left", padx=(6, 0))
    ui.tooltip(
        compare_result,
        "シートを変更せず，現在の値と元の提案を比較します．反映を確認できた場合だけ自動で記録します．\n"
        "未反映に見えても，Google側で処理中の要求がまだ反映されていないだけのことがあります．\n"
        "「適用されていなかった」と記録する前に，送信から十分な時間がたっているか確認してください．",
    )
    restore_veto = ttk.Button(hist_recovery, name="restore_veto", text="却下を解除", state="disabled")
    restore_veto.pack(side="left", padx=(6, 0))
    ui.tooltip(restore_veto, "選んだファイルの却下記録を確認・解除します．解除しても送信や出力は行いません．")
    undo_start = ttk.Button(hist_recovery, name="undo_start", text="変更を取り消す", state="disabled")
    undo_start.pack(side="left", padx=(6, 0))
    ui.tooltip(undo_start, "選択した適用を取り消す案を作成し，確認画面を表示します．自動では適用されません．")
    undo_delete = ttk.Button(hist_recovery, name="undo_delete", text="取り消し記録を削除", state="disabled")
    undo_delete.pack(side="left", padx=(6, 0))
    ui.tooltip(undo_delete, "選択した依頼の取り消し記録だけを削除します．シートの内容は変わりません．")

    hist_table = ui.treeview(
        hist_tab,
        (
            ("date", "日時", 150, False),
            ("status", "結果", 125, False),
            ("ops", "内容", 165, True),
            ("reference", "履歴ID・依頼番号", 185, True),
            ("name", "ファイル名", 155, True),
            ("id", "スプレッドシートID", 190, True),
        ),
        minwidth=80,
        name="history_table",
        wrap=True,
    )
    # IDs and reference numbers stay in the row (copy, details) but not in the default view.
    hist_table.configure(displaycolumns=("date", "status", "ops", "name"))
    hist_table.tag_configure("attention", foreground=ui.DANGER_FG, background=ui.DANGER_BG)

    state = {
        "selected_book": None,
        "switching_book": False,
        "editor": None,
        "summaries": [],
        "comparing": False,
        "finding_proposal": False,
        "undoing": False,
        "history_context": None,
        "history_job": None,
        "history_generation": 0,
        "copy_ref_tip": dashboard_data.copy_reference_tooltip((), ""),
    }
    ui.tooltip(copy_reference, lambda: state["copy_ref_tip"])
    history_rows, row_actions = [], {}
    tabs_cache, fetching, failed = {}, set(), set()
    meta_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    compare_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    history_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    proposal_worker = ThreadWorker(root, interval_ms=80, serialize=False)

    def fetch_metadata(book, *, force=False):
        if not book or book in fetching:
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
        footer_status.set(f"設定を保存しました（{store.book_title(book) or dashboard_data._short_id(book)}）")
        if editor is not None and editor.book == book:
            editor.reset_draft()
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
            auto_load_scopes=auto_fetch,
        )
        editor.pack(fill="both", expand=True)
        state["editor"] = editor
        fetch_meta_button.configure(state="normal")
        if tabs is not None:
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
                wraplength=480,
                justify="left",
            ).pack(anchor="nw", pady=16)

    def cancel_history_search():
        ui.cancel_after(root, state["history_job"])
        state["history_job"] = None

    def run_history_search():
        state["history_job"] = None
        load_history_page(reset=True)

    def schedule_history_search(*_args):
        sync_copy_reference_button()
        state["history_job"] = ui.schedule_debounced(
            root, state["history_job"], dashboard_data.HISTORY_SEARCH_DELAY_MS, run_history_search
        )

    def load_more_history():
        load_history_page(reset=state["history_job"] is not None)

    def render_history(rows, *, reset, context):
        titles, vetoed = context
        if reset:
            hist_table.delete(*hist_table.get_children())
            row_actions.clear()
        for row in rows:
            attempt_id, copy_refs, values, attention = dashboard_data.history_row_view(
                store, row, vetoed=vetoed, titles=titles
            )
            iid = hist_table.insert("", "end", values=values, tags=("attention",) if attention else ())
            row_actions[iid] = (attempt_id, copy_refs)
        on_hist_select()

    def update_history_titles(titles):
        for iid, title in dashboard_data.history_title_updates(history_rows, row_actions, titles):
            if hist_table.exists(iid):
                hist_table.set(iid, "name", title)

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
        if state["history_context"] is not None:
            _, vetoed = state["history_context"]
            state["history_context"] = (snapshot.titles, vetoed)
        render_book_list()
        update_history_titles(snapshot.titles)

    def load_history_page(*, reset=False, titles=None):
        # Every request supersedes earlier ones; a worker result whose
        # generation no longer matches is stale and is discarded below.
        generation = state["history_generation"] + 1
        state["history_generation"] = generation
        if reset:
            cancel_history_search()
            context = dashboard_data.load_history_context(store, titles=titles)
        elif state["history_context"] is None:
            context = state["history_context"] = dashboard_data.load_history_context(store)
        else:
            context = state["history_context"]
        category = dashboard_data.HISTORY_FILTERS.get(hist_status_filter.get())
        query = hist_filter.get()
        cursor = None if reset or not history_rows else (history_rows[-1][4], history_rows[-1][0])
        if dashboard_data.partial_history_search(query):
            # A LIKE over every attempt cannot use an index, so it runs in the
            # worker; the indexed exact/empty paths stay synchronous.
            history_more.configure(state="disabled")

            def work():
                return dashboard_data.history_page(store, query, status_class=category, cursor=cursor)

            def done(result, error):
                if generation != state["history_generation"]:
                    return
                if error is not None:
                    footer_status.set("依頼の記録を検索できませんでした．保存先を確認してください．")
                    history_more.configure(state="normal" if history_rows else "disabled")
                    return
                rows, more = result
                if reset:
                    history_rows.clear()
                    state["history_context"] = context
                history_rows.extend(rows)
                history_more.configure(state="normal" if more else "disabled")
                render_history(rows, reset=reset, context=context)

            history_worker.submit(work, done)
            return
        if reset:
            history_rows.clear()
            state["history_context"] = context
        rows, more = dashboard_data.history_page(store, query, status_class=category, cursor=cursor)
        history_rows.extend(rows)
        history_more.configure(state="normal" if more else "disabled")
        render_history(rows, reset=reset, context=context)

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
        load_history_page(reset=True, titles=titles)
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

    def selected_history():
        sel = hist_table.selection()
        return row_actions.get(sel[0], (None, ())) if sel else (None, ())

    def sync_copy_reference_button():
        _attempt_id, refs = selected_history()
        query = hist_filter.get()
        copy_reference.configure(text=dashboard_data.copy_reference_label(refs, query))
        state["copy_ref_tip"] = dashboard_data.copy_reference_tooltip(refs, query)

    def undo_record_exists(attempt_id):
        if not attempt_id:
            return False
        try:
            return (
                store.db.execute(
                    "SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
                is not None
            )
        except Exception:
            return False

    def is_undo_attempt(attempt_id):
        """True when this history row is an undo attempt for an earlier trial."""
        if not attempt_id:
            return False
        try:
            return store.undo_prior_for(attempt_id) is not None
        except Exception:
            return False

    def undo_available(attempt_id):
        """A live (unexpired, APPLIED, same-book) undo record for this row."""
        if not attempt_id:
            return False
        try:
            return store.undo_snapshot(attempt_id) is not None
        except Exception:
            return False

    def on_hist_select(_event=None):
        attempt_id, refs = selected_history()
        selected_row = next((row for row in history_rows if row[0] == attempt_id), None)
        buttons = {
            "open_from_hist": open_from_hist,
            "attempt_details": attempt_details,
            "copy_reference": copy_reference,
            "copy_book_id": copy_book_id,
            "open_sheet": open_sheet,
            "review_again": review_again,
            "compare_result": compare_result,
            "restore_veto": restore_veto,
        }
        states = dashboard_data.history_action_states(
            attempt_id,
            selected_row,
            has_refs=bool(refs),
            comparing=state["comparing"],
            undo=is_undo_attempt(attempt_id),
        )
        for name, enabled in states.items():
            buttons[name].configure(state="normal" if enabled else "disabled")
        undo_start.configure(state="normal" if undo_available(attempt_id) else "disabled")
        undo_delete.configure(state="normal" if undo_record_exists(attempt_id) else "disabled")
        sync_copy_reference_button()

    def copy_selected_book_id():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        if row and ui.copy_text(root, row[3]):
            footer_status.set("スプレッドシートIDをコピーしました．")

    def open_selected_sheet():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        if row and row[3] and not row[3].startswith(dashboard_data.STANDALONE_GAS):
            webbrowser.open(f"https://docs.google.com/spreadsheets/d/{row[3]}/edit")

    def copy_selected_diagnostic():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        try:
            from importlib.metadata import version

            app_version = version("spsheet-auto")
        except Exception:
            app_version = "unknown"
        report = dashboard_data.diagnostic_text(
            row,
            version=app_version,
            platform_name=sys.platform,
            stage=row and store.attempt_stage(attempt_id),
            reason=row and store.attempt_reason(attempt_id),
        )
        if ui.copy_text(root, report):
            footer_status.set("シート内容やファイルパスを含まない診断情報をコピーしました．")

    def start_undo_selected():
        if state["undoing"] or state["finding_proposal"] or state["comparing"]:
            return
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row or not undo_available(attempt_id):
            return
        if not messagebox.askyesno(
            "変更を取り消す",
            "選択した適用を取り消す案を作成し，確認画面を表示しますか？\n"
            "取り消しは通常の確認画面を通ります．自動では適用されません．",
            parent=root,
            default="no",
        ):
            return
        # The undo review opens its own Tk root; hide this one meanwhile.
        state["undoing"] = True
        root.withdraw()
        try:
            from spsheet_write.cli import execute_undo_local

            result = execute_undo_local(attempt_id=attempt_id, project=None, report=lambda message, **_kwargs: None)
        except Exception as exc:
            result = exc
        finally:
            root.deiconify()
            state["undoing"] = False
        if isinstance(result, Exception):
            messagebox.showerror(
                "取り消しを開始できません",
                f"取り消し案を作成できませんでした（{type(result).__name__}）．",
                parent=root,
            )
            on_hist_select()
            return
        footer_status.set(
            "取り消しの確認が終わりました．結果は「依頼の記録」で確認してください．"
            if getattr(result, "code", 1) == 0
            else "取り消しを適用できませんでした．結果は「依頼の記録」で確認してください．"
        )
        load_history_page(reset=True)

    def delete_undo_selected():
        attempt_id, _ = selected_history()
        if not attempt_id or not undo_record_exists(attempt_id):
            return
        if not messagebox.askyesno(
            "取り消し記録を削除",
            "選択した依頼の取り消し記録を削除しますか？\n"
            "削除後はこの変更を取り消せなくなります．シートの内容は変わりません．",
            parent=root,
            default="no",
        ):
            return
        try:
            with access.exclusive(access.home()):
                deleted = store.delete_undo_snapshot(attempt_id)
        except access.Busy:
            messagebox.showerror("削除できません", "別の依頼を処理中です．終了後に再度お試しください．", parent=root)
            return
        except OSError, sqlite3.Error, ValueError:
            messagebox.showerror("削除できません", "実行ロックと履歴DBを確認してください．", parent=root)
            return
        footer_status.set("取り消し記録を削除しました．" if deleted else "取り消し記録がありませんでした．")
        on_hist_select()

    def review_selected_proposal():
        if state["finding_proposal"]:
            return
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row or is_undo_attempt(attempt_id):
            return
        # A veto-filtered subset trial records the subset fingerprint; the
        # file and the retry guard both identify the original proposal.
        file_ref = dashboard_data.file_proposal_ref(store, attempt_id, row[2])

        def located(path, error):
            state["finding_proposal"] = False
            if error is not None:
                path = None
            path = path or filedialog.askopenfilename(
                parent=root,
                title="人が再確認する変更案を選択",
                filetypes=[("JSON", "*.json"), ("すべてのファイル", "*.*")],
            )
            if not path:
                on_hist_select()
                return
            # The retry opens its own Tk root and loop; hide this one so it cannot be re-entered or closed meanwhile.
            root.withdraw()
            try:
                from spsheet_write.cli import main as write_main

                if not row[2]:
                    raise ValueError("元の変更案を特定できません．")
                result = write_main(["retry", str(path)], expected_ref=file_ref)
            except SystemExit as exc:  # argparse refuses an unreadable or invalid file this way.
                result = exc.code if type(exc.code) is int else 1
            except Exception as exc:
                result = exc
            finally:
                root.deiconify()
            if isinstance(result, Exception):
                on_hist_select()
                messagebox.showerror(
                    "再確認できません", f"変更案を再確認できませんでした．\n{type(result).__name__}", parent=root
                )
                return
            footer_status.set(
                "変更案の再確認が終わりました．結果は「依頼の記録」で確認してください．"
                if result == 0
                else "変更の適用や候補の出力を確認できません．再送せず「依頼の記録」で結果を確認してください．"
            )
            load_history_page(reset=True)

        # Reading and fingerprinting a large proposal stays off the UI thread.
        location = store.attempt_proposal(attempt_id)
        state["finding_proposal"] = True
        review_again.configure(state="disabled")
        footer_status.set("変更案を探しています…")
        proposal_worker.submit(lambda: dashboard_data.find_proposal(row[2], location, original_ref=file_ref), located)

    def compare_selected_proposal():
        if state["comparing"] or state["finding_proposal"]:
            return
        attempt_id, _ = selected_history()
        if not attempt_id:
            return
        attempt = store.attempt(attempt_id)

        def manual_record(current, prompt, *, expected=None):
            """The existing manual settlement dialog: ask, then record once."""
            answer = messagebox.askyesnocancel("照合結果を記録", prompt, parent=root, default="cancel")
            if answer is None:
                return False
            if expected is not None and answer != expected:
                messagebox.showerror("記録できません", "記録済みの結果と一致しないため，記録しません．", parent=root)
                return False
            try:
                recorded = dashboard_data.record_resolution(store, attempt_id, current, applied=answer)
            except access.Busy:
                messagebox.showerror(
                    "記録できません", "別の依頼を処理中です．終了後に再度照合してください．", parent=root
                )
                return False
            except OSError, ValueError, sqlite3.Error:
                messagebox.showerror("記録できません", "実行ロックと履歴の保存先を確認してください．", parent=root)
                return False
            if not recorded:
                messagebox.showerror(
                    "記録できません", "状態が変わりました．履歴を読み込み直してください．", parent=root
                )
            load_history_page(reset=True)
            return recorded

        def begin_compare(plan, selected):
            try:
                pre_values = store.pre_send_values(attempt_id)
            except Exception as exc:
                on_hist_select()
                messagebox.showerror(
                    "照合できません", f"変更案を照合できませんでした（{type(exc).__name__}）．", parent=root
                )
                return
            state["comparing"] = True
            compare_result.configure(state="disabled")
            footer_status.set("現在値と提案を照合しています…")

            def finish_comparison(result, error):
                state["comparing"] = False
                try:
                    if error is not None:
                        footer_status.set("変更案を照合できませんでした．")
                        messagebox.showerror(
                            "照合できません", f"変更案を照合できませんでした（{type(error).__name__}）．", parent=root
                        )
                        return
                    messagebox.showinfo("現在値と提案値の照合", dashboard_data.comparison_report(result), parent=root)
                    footer_status.set("現在値と提案の照合が終わりました．")
                    row = store.attempt(attempt_id)
                    if not row or row[6] not in ("UNKNOWN", "DISPATCHING"):
                        return
                    verdict = dashboard_data.resolution_verdict(result)
                    if verdict is not None:
                        # Applied-only: a verified read-back through the same
                        # exclusive, atomic path as a person's verified answer.
                        # "Not applied" never reaches here; the person decides
                        # below after checking enough time has passed.
                        try:
                            recorded = dashboard_data.record_resolution(store, attempt_id, row[6], applied=verdict)
                        except access.Busy:
                            messagebox.showerror(
                                "記録できません", "別の依頼を処理中です．終了後に再度照合してください．", parent=root
                            )
                            return
                        except OSError, ValueError, sqlite3.Error:
                            messagebox.showerror(
                                "記録できません", "実行ロックと履歴の保存先を確認してください．", parent=root
                            )
                            return
                        if not recorded:
                            messagebox.showerror(
                                "記録できません", "状態が変わりました．履歴を読み込み直してください．", parent=root
                            )
                        else:
                            footer_status.set("照合結果を記録しました．反映されていたことを確認しました．")
                        load_history_page(reset=True)
                        return
                    manual_record(
                        row[6],
                        "スプレッドシートの変更履歴で確かめた結果を記録します．送信や再送はしません．\n"
                        "「いいえ」の前に，送信から十分な時間がたっているか確認してください．\n\n"
                        "はい　　　：適用されていた\nいいえ　　：適用されていなかった（人が再確認できるようになります）\n"
                        "キャンセル：記録しない",
                    )
                finally:
                    on_hist_select()

            def work():
                from spsheet_core import google

                return dashboard_data.compare_prepared_write(
                    plan, selected, lambda: google.reader().http_client, pre_values=pre_values
                )

            compare_worker.submit(work, finish_comparison)

        def located(path, error):
            state["finding_proposal"] = False
            if error is not None:
                path = None
            path = path or filedialog.askopenfilename(
                parent=root,
                title="照合する元の変更案を選択",
                filetypes=[("JSON", "*.json"), ("すべてのファイル", "*.*")],
            )
            if not path:
                on_hist_select()
                return
            try:
                from spsheet_write.changes import load_plan

                plan = load_plan(Path(path))
                selected = dashboard_data.prepare_unresolved_write(store, attempt_id, plan)
            except Exception as exc:
                on_hist_select()
                messagebox.showerror(
                    "照合できません", f"変更案を照合できませんでした（{type(exc).__name__}）．", parent=root
                )
                return
            begin_compare(plan, selected)

        def located_undo(prepared, error):
            state["finding_proposal"] = False
            if error is not None:
                on_hist_select()
                # prepare_unresolved_undo raises only fixed, value-free reasons.
                reason = (
                    str(error)
                    if isinstance(error, ValueError)
                    else (f"変更案を照合できませんでした（{type(error).__name__}）．")
                )
                messagebox.showerror("照合できません", reason, parent=root)
                return
            plan, selected = prepared
            begin_compare(plan, selected)

        pending_result = dashboard_data.history_pending_result(store, attempt_id)
        if pending_result is not None:
            # The known effect is already recorded and the pre-send values
            # are gone, so there is no sheet comparison to run. Show the
            # recorded result and settle it only through the same manual
            # dialog as an unknown result; never record automatically.
            messagebox.showinfo("履歴未確定の記録", dashboard_data.history_pending_report(pending_result), parent=root)
            manual_record(
                "HISTORY_PENDING",
                "記録済みの結果を履歴に確定します．送信や再送はしません．\n\n"
                "はい　　　：適用されていた\nいいえ　　：適用されていなかった（人が再確認できるようになります）\n"
                "キャンセル：記録しない",
                expected=pending_result,
            )
            on_hist_select()
            return

        if is_undo_attempt(attempt_id):
            # An undo proposal was never a file: rebuild it from the prior
            # trial's saved record instead of asking for a proposal file.
            # Rebuilding and verifying stay off the UI thread.
            state["finding_proposal"] = True
            compare_result.configure(state="disabled")
            footer_status.set("取り消しの記録から変更案を作成しています…")
            proposal_worker.submit(lambda: dashboard_data.prepare_unresolved_undo(store, attempt_id), located_undo)
            return

        # Reading and fingerprinting a large proposal stays off the UI thread.
        location = store.attempt_proposal(attempt_id)
        file_ref = dashboard_data.file_proposal_ref(store, attempt_id, attempt[2] if attempt else None)
        state["finding_proposal"] = True
        compare_result.configure(state="disabled")
        footer_status.set("変更案を探しています…")
        proposal_worker.submit(
            lambda: dashboard_data.find_proposal(attempt[2] if attempt else None, location, original_ref=file_ref),
            located,
        )

    def manage_vetoes():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        # From the permissions tab the selected file is used; from history, the selected row's file.
        if notebook.select() == str(hist_tab):
            book = row[3] if row else None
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
            wraplength=520,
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
            after = "再依頼" if is_read else "再送"
            if not messagebox.askyesno(
                "却下を解除",
                f"この却下を解除しますか？\n対象：{book_label}\n{labels.get(digest, digest)}\n\n解除後は人の確認を経て{after}できます．",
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
                load_history_page(reset=True)
                footer_status.set(
                    "却下を解除しました．取得は人の確認が必要です．"
                    if is_read
                    else "却下を解除しました．変更案は人の確認が必要です．"
                )
            else:
                messagebox.showinfo(
                    "解除されていません", "却下の状態が変わったため，一覧を更新してください．", parent=dialog
                )

        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), guard_modal_child=True, focus=dialog)

    def copy_attempt_reference():
        _, refs = selected_history()
        reference = dashboard_data.select_copy_reference(refs, hist_filter.get())
        if reference and ui.copy_text(root, reference):
            kind = dashboard_data.reference_kind(reference) or "番号"
            footer_status.set(f"{kind}をコピーしました．")

    def show_attempt_details():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row:
            return
        summary_text, developer_text = dashboard_data.attempt_detail_sections(store, row)
        conclusion_text, _, rest_summary = summary_text.partition("\n\n")
        request_ref = row[1] or ""
        dialog = ui.modal_dialog(root, name="attempt_detail_dialog", title="依頼の詳細")
        ui.fit_window(dialog, 580, 360, min_width=460, min_height=260)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        footer_bar = ttk.Frame(body)
        footer_bar.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(body, side="bottom", pady=(10, 0))
        conclusion_label = ttk.Label(
            body,
            name="detail_conclusion_text",
            text=conclusion_text,
            justify="left",
            wraplength=540,
        )
        conclusion_label.pack(anchor="w", fill="x")
        ui.wrap_to(conclusion_label, body, 36)
        if request_ref:
            req_row = ttk.Frame(body, name="detail_request_row")
            req_row.pack(fill="x", pady=(6, 0))
            ttk.Label(
                req_row,
                text=f"依頼番号　{dashboard_data.short_request_ref(request_ref)}",
                style="Hint.TLabel",
            ).pack(side="left")
            req_copied = tk.StringVar(dialog, value="")

            def copy_request_ref():
                if ui.copy_text(root, request_ref):
                    req_copied.set("コピーしました．")
                    footer_status.set("依頼番号をコピーしました．")

            copy_req_btn = ttk.Button(
                req_row,
                name="detail_copy_request",
                text="依頼番号をコピー",
                style="Compact.TButton",
                command=copy_request_ref,
            )
            copy_req_btn.pack(side="left", padx=(8, 0))
            ui.tooltip(copy_req_btn, f"完全な依頼番号（{request_ref}）をコピーします．")
            ttk.Label(req_row, textvariable=req_copied, style="Hint.TLabel").pack(side="left", padx=(8, 0))
        summary_label = ttk.Label(
            body,
            name="detail_summary_text",
            text=rest_summary,
            justify="left",
            wraplength=540,
        )
        if rest_summary:
            summary_label.pack(anchor="w", fill="x", pady=(8, 0))
            ui.wrap_to(summary_label, body, 36)

        toggle_row = ttk.Frame(body)
        toggle_row.pack(fill="x", pady=(12, 4))
        dev_frame = ttk.Frame(body, name="detail_developer_frame")
        dev_text = ui.text_box(
            dev_frame,
            name="detail_developer_text",
            readonly=True,
            mono=True,
            height=9,
            wrap="word",
            scroll="y",
            padx=8,
            pady=6,
        )
        dev_text.insert("1.0", developer_text)
        dev_text.configure(state="disabled")
        dev_text.pack(side="left", fill="both", expand=True)

        expanded = {"open": False, "collapsed_height": 360}

        def copy_developer():
            if ui.copy_text(root, developer_text):
                footer_status.set("開発者向けの詳細をコピーしました．")

        copy_dev_button = ttk.Button(toggle_row, text="詳細をコピー", command=copy_developer)

        def toggle_developer():
            expanded["open"] = not expanded["open"]
            if expanded["open"]:
                expanded["collapsed_height"] = max(dialog.winfo_height(), 360)
                toggle_button.configure(text="開発者向けの詳細を隠す")
                copy_dev_button.pack(side="right")
                dev_frame.pack(fill="both", expand=True, pady=(4, 0))
                ui.fit_window(dialog, max(dialog.winfo_width(), 580), max(dialog.winfo_height(), 480))
            else:
                toggle_button.configure(text="開発者向けの詳細を表示")
                copy_dev_button.pack_forget()
                dev_frame.pack_forget()
                ui.fit_window(dialog, max(dialog.winfo_width(), 580), expanded["collapsed_height"])

        toggle_button = ttk.Button(
            toggle_row,
            name="detail_toggle",
            text="開発者向けの詳細を表示",
            command=toggle_developer,
        )
        toggle_button.pack(side="left")
        ui.tooltip(toggle_button, "内部コード，依頼番号，履歴ID，提案参照，共有記録のハッシュを表示します．")

        close_btn = ttk.Button(footer_bar, name="detail_close", text="閉じる", command=dialog.destroy)
        close_btn.pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), guard_modal_child=True, focus=close_btn)
        dialog.wait_window()

    def open_selected_history_book(_event=None):
        sel = hist_table.selection()
        if not sel:
            return
        book = hist_table.item(sel[0], "values")[5]
        if not book:
            return
        notebook.select(perm_tab)
        book_filter.set("")
        refresh(select_book=book)

    def check_environment():
        try:
            rows = list(run_local_environment_checks(root))
        except Exception:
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
            mode_label.configure(style="Hint.TLabel" if mode_is_ok else "Warn.TLabel")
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

    hist_filter.trace_add("write", schedule_history_search)
    history_more.configure(command=load_more_history)
    hist_table.bind("<<TreeviewSelect>>", on_hist_select)
    attempt_details.configure(command=show_attempt_details)
    copy_reference.configure(command=copy_attempt_reference)
    copy_diagnostic.configure(command=copy_selected_diagnostic)
    copy_book_id.configure(command=copy_selected_book_id)
    open_sheet.configure(command=open_selected_sheet)
    review_again.configure(command=review_selected_proposal)
    undo_start.configure(command=start_undo_selected)
    undo_delete.configure(command=delete_undo_selected)
    compare_result.configure(command=compare_selected_proposal)
    restore_veto.configure(command=manage_vetoes)
    veto_from_files.configure(command=manage_vetoes)
    hist_table.bind("<Double-1>", open_selected_history_book)
    open_from_hist.configure(command=open_selected_history_book)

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
        cancel_history_search()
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
