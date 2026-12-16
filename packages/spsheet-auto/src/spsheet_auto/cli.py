"""Permission-first management UI and CLI entry points for spsheet-auto."""
import argparse
import queue
import sqlite3
import sys
import threading
import time

from spsheet_core import access, extract_id, outcome


RECOVERY = {
    "DISPATCHING": "処理中の可能性があります．再送せず，実行側の終了と対象の状態を確認してください．",
    "UNKNOWN": "再送せず，照合番号で依頼を特定し，対象の変更履歴を確認してください．",
    "HISTORY_PENDING": "外部の処理は成功しました．再実行せず，保存先と履歴DBの状態を確認してください．",
    "VISIBLE_UNCONFIRMED": "すでに公開された可能性があります．再公開せず，公開先のファイルと共有記録を照合してください．",
}
# Display names for recorded codes. The code itself stays visible where people reconcile records.
ATTEMPT_STATES = {
    "DISPATCHING": "送信中・要照合", "UNKNOWN": "結果未確認", "VISIBLE_UNCONFIRMED": "公開状態未確定",
    "APPLIED": "適用済み", "REJECTED_NOT_APPLIED": "送信拒否", "ABORTED_PRE_SEND": "適用前に停止",
    "NOOP": "変更なし", "DECLINED": "見送り", "EXPORTED": "候補出力済み",
    "PRIVATE_STAGE": "非公開で準備中", "READY": "公開準備済み", "PUBLISHED": "公開済み",
    "PREPARED": "準備中", "REVIEW": "確認中",
}
ATTEMPT_ACTIONS = {"sheets_write": "Sheets変更", "pivot_create": "ピボット作成",
                   "read": "データ取得", "gas": "GAS候補", "release": "公開"}
EFFECTS = {"none": "反映なし", "applied": "適用済み", "unknown": "不明", "exported": "候補出力済み",
           "published": "公開済み", "possibly_visible": "公開された可能性あり"}
RESOLUTIONS = {"unresolved": "未照合", "verified_applied": "適用を確認済み",
               "verified_not_applied": "未適用を確認済み", "manual_review": "人が照合中"}
PHASES = {"INTENT": "出力前の記録", "EXPORTED": "出力済み", "ABORTED": "中止",
          "PENDING": "未確定", "CONFIRMED": "確定"}


def labelled(names, code):
    return f"{names[code]}（{code}）" if code in names else code


def attempt_state(state, effect, action=None):
    if state == "HISTORY_PENDING":
        if effect == "exported":
            return "候補出力済み・履歴未確定"
        return "未適用・履歴未確定" if effect == "none" else "処理済み・履歴未確定"
    if action == "gas":
        if state in ("ABORTED_PRE_SEND", "REJECTED_NOT_APPLIED"):
            return "候補出力前に停止"
        if state == "READY":
            return "候補出力の準備済み"
        if state == "DISPATCHING":
            return "候補出力中・要照合"
    if action == "read" and state == "NOOP":
        return "照合済み"
    return ATTEMPT_STATES.get(state, "状態確認が必要")


def attempt_counts(selected, unselected, *, detail=False):
    if not selected and not unselected:
        return ""
    if not selected:
        # The pre-approval reservation stores (0, N), not a decision to exclude N operations.
        text = f"提案 {unselected}件・承認記録なし"
    elif detail:
        text = f"提案　{selected + unselected}件\n選択　{selected}件\n未選択　{unselected}件"
    else:
        text = f"{selected}選択・{unselected}未選択"
    return text + ("\n" if detail else "")


def attempt_notes(store, attempt_id):
    """What a read attempt fetched and why an attempt stopped, as detail lines."""
    lines = ""
    job = store.db.execute("SELECT operations FROM jobs WHERE digest=?", (attempt_id,)).fetchone()
    if job and job[0]:
        lines += f"\n内容　{job[0]}"
    reason = store.attempt_reason(attempt_id)
    if reason:
        stage = store.attempt_stage(attempt_id)
        if stage in outcome.STAGES:
            lines += f"\n段階　{labelled(outcome.STAGES, stage)}"
        if reason in outcome.REASONS:
            lines += f"\n理由　{labelled(outcome.REASONS, reason)}"
    return lines


def attempt_evidence(store, attempt_id, state):
    candidate = store.gas_candidate_intent(attempt_id)
    if candidate:
        ident, digest, base, phase = candidate
        return (f"\n\nGAS候補の記録　{labelled(PHASES, phase)}\n候補ID　{ident}\n基準世代　{base}\nSHA-256　{digest}"
                + ("\n出力の有無と内容を照合し，再出力しないでください．" if phase == "INTENT" else ""))
    receipt = store.publication_receipt(attempt_id)
    if not receipt:
        return ""
    project, scope, locator, digest, phase = receipt
    if state == "PUBLISHED" and phase == "CONFIRMED":
        return (f"\n\n公開の記録　{labelled(PHASES, phase)}\n案件　{project}\n範囲　{scope}\n"
                f"保存先　{locator}\nSHA-256　{digest}")
    if phase == "PENDING":
        return f"\n\n公開状態未確定\n案件　{project}\n範囲　{scope}\n照合先　{locator}\nSHA-256　{digest}"
    return ""


def managed_books(store):
    return sorted({row[0] for row in store.db.execute(
        "SELECT book FROM books UNION SELECT book FROM jobs UNION SELECT book FROM rules "
        "UNION SELECT book FROM headers UNION SELECT book FROM appends "
        "UNION SELECT book FROM disclosures UNION SELECT book FROM managed"
        " UNION SELECT book FROM attempts"
    )})


def _short_id(book):
    return book if len(book) <= 14 else f"{book[:6]}…{book[-4:]}"


def _book_summary(store, book, titles):
    policy = store.snapshot_policy(book)
    allowed = sum(
        1 for action, _, _ in policy.rules
        if action not in access.ALWAYS_REVIEWED and policy.mode(action) == "許可"
    )
    denied = sum(1 for _action, mode, _until in policy.rules if mode == "禁止")
    limit = "詳細" if policy.ceiling == "full" else "限定"
    auto = "詳細" if policy.auto == "full" else "限定"
    title = titles.get(book, "")
    display = f"{title}（{_short_id(book)}）" if title else book
    scopes = len(policy.header_ranges) + len(policy.append_tabs)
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

    paned = ttk.Frame(perm_tab)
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
    # Tk's ttk.PanedWindow orientation is immutable. Keep both drafts alive on resize.
    compact_panes = None

    def fit_management_panes(event):
        nonlocal compact_panes
        compact = event.width < 900
        if compact == compact_panes:
            return
        compact_panes = compact
        paned.columnconfigure(0, weight=1 if compact else 2)
        paned.columnconfigure(1, weight=0 if compact else 3)
        paned.rowconfigure(0, weight=1, uniform="rows" if compact else "")
        paned.rowconfigure(1, weight=2 if compact else 0, uniform="rows" if compact else "")
        left.grid(row=0, column=0, sticky="nsew")
        right.grid(row=int(compact), column=int(not compact), sticky="nsew")

    paned.bind("<Configure>", fit_management_panes, add="+")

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
    hist_actions = ttk.Frame(hist_tab)
    hist_actions.pack(fill="x", pady=(0, 6))
    history_more = ttk.Button(hist_actions, text="さらに読み込む")
    history_more.pack(side="right", padx=(6, 0))
    copy_reference = ttk.Button(hist_actions, text="照合番号をコピー", state="disabled")
    copy_reference.pack(side="left")
    open_from_hist = ttk.Button(hist_actions, text="選択したファイルの権限を開く", style="Soft.TButton", state="disabled")
    open_from_hist.pack(side="right", padx=(6, 0))
    attempt_details = ttk.Button(hist_actions, text="試行の詳細", state="disabled")
    attempt_details.pack(side="right")

    hist_frame = ttk.Frame(hist_tab)
    hist_frame.pack(fill="both", expand=True)
    hist_table = ttk.Treeview(
        hist_frame,
        columns=("date", "status", "ops", "reference", "name", "id"),
        show="headings",
        selectmode="browse",
    )
    for col, heading, width, stretch in (
        ("date", "日時", 150, False),
        ("status", "結果", 125, False),
        ("ops", "操作", 165, True),
        ("reference", "照合番号", 185, True),
        ("name", "ファイル名", 155, True),
        ("id", "スプレッドシートID", 190, True),
    ):
        hist_table.heading(col, text=heading, anchor="w")
        hist_table.column(col, width=width, minwidth=80, stretch=stretch)
    ui.scroll_when_needed(hist_table)
    ui.scroll_when_needed(hist_table, "x")
    hist_table.pack(side="left", fill="both", expand=True)

    # --- State & async metadata loading ---
    state = {
        "selected_book": None,
        "switching_book": False,
        "editor": None,
        "tabs_cache": {},     # book -> list[tab dict]
        "fetching": set(),    # books currently being fetched
        "failed": set(),      # books whose metadata fetch failed
        "summaries": [],
        "history_rows": [],
        "history_attempt_ids": {},
        "history_copy_refs": {},
        "history_cursors": {"jobs": None, "attempts": None},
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
            expected = payload.get("__policy_snapshot__")
            if expected is None:
                store.update(book, changes, headers=headers, append_ids=append_ids,
                             disclosure=disclosure, auto_disclosure=auto_disclosure)
            else:
                result = store.compare_update(
                    book, expected, payload.get("__dirty_fields__", ()), changes,
                    headers=headers, append_ids=append_ids,
                    disclosure=disclosure, auto_disclosure=auto_disclosure,
                )
        except (ValueError, OverflowError, sqlite3.Error):
            messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
            return False
        if expected is not None and isinstance(result, access.PolicyConflict):
            editor = state["editor"]
            if editor is not None and editor.book == book:
                editor.show_conflict(result.current)
            footer_status.set("編集中に設定が変わったため保存していません．")
            return False
        if expected is not None and isinstance(result, access.PolicyExpired):
            editor = state["editor"]
            if editor is not None and editor.book == book:
                editor.show_conflict(result.current, expired=True)
            footer_status.set("期限が切れた許可を含むため保存していません．")
            return False
        footer_status.set(f"設定を保存しました（{store.book_title(book) or _short_id(book)}）")
        editor = state["editor"]
        if editor is not None and editor.book == book:
            editor.reset_draft()
        refresh_lists_only()
        return True

    def ask_draft_action(reason):
        dialog = tk.Toplevel(root)
        dialog.title("未保存の変更")
        dialog.transient(root)
        dialog.resizable(False, False)
        ui.fit_window(dialog, 480, 180, min_width=440, min_height=160)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"権限設定に未保存の変更があります．\n{reason}の前に，変更を保存するか破棄してください．",
                  justify="left").pack(anchor="w", fill="x", expand=True)
        # Closing the dialog in any way keeps the draft and returns to editing.
        result = ["continue"]
        buttons = ttk.Frame(body)
        buttons.pack(side="bottom", fill="x", pady=(14, 0))
        back = None
        for label, value, style, side in (("編集に戻る", "continue", "TButton", "left"),
                                          ("保存", "save", "Primary.TButton", "right"),
                                          ("変更を破棄", "discard", "TButton", "right")):
            button = ttk.Button(buttons, text=label, style=style,
                                command=lambda v=value: (result.__setitem__(0, v), dialog.destroy()))
            button.pack(side=side, padx=(0, 0) if side == "left" else (6, 0))
            back = back or button
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.bind("<Escape>", lambda _e: dialog.destroy())
        back.focus_set()
        dialog.grab_set()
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
                text="登録済みのスプレッドシートはありません．\n上の欄にURLかIDを入力し，「追加して開く」を押してください．取得や変更を依頼したファイルもここに表示されます．",
                style="Hint.TLabel", wraplength=480, justify="left",
            ).pack(anchor="nw", pady=16)

    def render_history():
        query = hist_filter.get().strip().casefold()
        titles = store.book_titles()
        hist_table.delete(*hist_table.get_children())
        state["history_attempt_ids"] = {}
        state["history_copy_refs"] = {}
        rows = list(state["history_rows"])
        rows.sort(key=lambda row: (row[1], row[0] == "attempt", row[5]), reverse=True)
        for idx, item in enumerate(rows):
            if item[0] == "attempt":
                _, created, book, raw_state, action, attempt_id, request_ref, selected, unselected, effect, *_ = item
                status_text = attempt_state(raw_state, effect, action)
                count = attempt_counts(selected, unselected)
                ops = ATTEMPT_ACTIONS.get(action, "操作")
                if count:
                    ops += f"（{count}）"
                reference = _short_id(attempt_id) + (f"　{_short_id(request_ref)}" if request_ref else "")
                ref_text = f"{attempt_id} {request_ref or ''} {item[10] or ''}"
                copy_refs = tuple(ref for ref in (request_ref, attempt_id, item[10]) if ref)
            else:
                _, created, book, status_text, ops, digest = item
                status_text = {
                    "取得": "取得済み", "適用済み": "適用済み", "自動適用": "適用済み", "確認して適用": "適用済み",
                    "変更なし": "変更なし", "候補出力済み": "候補出力済み",
                    "結果未確認": "結果未確認", "送信中・結果未確認": "結果未確認",
                    "適用済み・履歴未確定": "適用済み・履歴未確定", "索引未確定": "履歴未確定",
                    "見送り": "見送り", "禁止": "禁止", "適用前に停止": "適用前に停止",
                    "送信拒否": "送信拒否", "候補出力前に拒否": "候補出力前に停止",
                    "候補出力前に停止": "候補出力前に停止", "取得失敗": "取得失敗", "取得中止": "取得中止",
                    "候補出力済み・履歴未確定": "候補出力済み・履歴未確定",
                }.get(status_text, "状態確認が必要")
                reference = digest[:12] + "…" if len(digest) > 16 else digest
                ref_text = digest
                copy_refs = (digest,)
            title = titles.get(book, "")
            haystack = f"{status_text} {ops} {title} {book} {ref_text}".casefold()
            if query and query not in haystack:
                continue
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
            iid = f"h-{idx}"
            hist_table.insert("", "end", iid=iid, values=(stamp, status_text, ops, reference, title or "—", book))
            state["history_copy_refs"][iid] = copy_refs
            if item[0] == "attempt":
                state["history_attempt_ids"][iid] = attempt_id
        on_hist_select()

    def refresh_lists_only():
        try:
            ids = managed_books(store)
            titles = store.book_titles()
            state["summaries"] = [_book_summary(store, b, titles) for b in ids]
        except sqlite3.Error:
            return
        render_book_list()
        load_history_page(reset=True)

    def load_history_page(*, reset=False):
        if reset:
            state["history_rows"] = []
            state["history_cursors"] = {"jobs": None, "attempts": None}
        category = {"取得・適用": "applied", "見送り・禁止・停止": "failure",
                    "未確認・失敗": "unresolved_or_failure"}.get(hist_status_filter.get())
        query = hist_filter.get().strip()
        normalized_ref = query.casefold()
        ref = query if query.startswith(("R-", "att-")) else (
            normalized_ref if len(normalized_ref) == 64 and all(ch in "0123456789abcdef" for ch in normalized_ref)
            else None
        )
        job_rows = store.history_page(status_class=category, ref=ref,
                                      cursor=state["history_cursors"]["jobs"], limit=100)
        attempt_rows = store.attempt_history_page(status_class=category, ref=ref,
                                                  cursor=state["history_cursors"]["attempts"], limit=100)
        state["history_rows"].extend(("job", *row[:-1], row[-1]) for row in job_rows)
        state["history_rows"].extend(("attempt", row[4], row[3], row[6], row[5], row[0], row[1],
                                      row[7], row[8], row[9], row[2]) for row in attempt_rows)
        if job_rows:
            state["history_cursors"]["jobs"] = (job_rows[-1][0], job_rows[-1][4])
        if attempt_rows:
            state["history_cursors"]["attempts"] = (attempt_rows[-1][4], attempt_rows[-1][0])
        history_more.configure(state="normal" if len(job_rows) == 100 or len(attempt_rows) == 100 else "disabled")
        render_history()

    def refresh(*, select_book=None):
        if not resolve_editor_draft("最新の状態への更新"):
            return
        try:
            ids = managed_books(store)
            titles = store.book_titles()
            is_paused = store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        state["summaries"] = [_book_summary(store, b, titles) for b in ids]
        if is_paused:
            banner.configure(style="Warn.TFrame")
            pause_label.configure(style="WarnStrong.TLabel")
            pause_var.set("自動実行は一時停止中です．許可済みの操作も毎回確認します．禁止設定は有効です．")
            pause_button.configure(text="自動実行を再開")
        else:
            banner.configure(style="Card.TFrame")
            pause_label.configure(style="Card.TLabel")
            pause_var.set("自動実行は有効です．許可した操作だけを確認なしで実行します．")
            pause_button.configure(text="自動実行を一時停止")

        target = select_book or state["selected_book"]
        if target and target not in ids:
            target = ids[0] if ids else None
        elif not target and ids:
            target = ids[0]
        state["selected_book"] = target
        render_book_list()
        if target:
            open_book(target, force=True)
        load_history_page(reset=True)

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
        state["failed"].discard(book_id)
        footer_status.set(f"対象ファイルを登録しました（{_short_id(book_id)}）")
        refresh(select_book=book_id)
        if auto_fetch:
            fetch_metadata(book_id, force=True)

    def on_hist_select(_event=None):
        sel = hist_table.selection()
        open_from_hist.configure(state="normal" if sel else "disabled")
        attempt_details.configure(state="normal" if sel and state["history_attempt_ids"].get(sel[0])
                                   else "disabled")
        copy_reference.configure(state="normal" if sel and state["history_copy_refs"].get(sel[0])
                                 else "disabled")

    def copy_attempt_reference():
        sel = hist_table.selection()
        if not sel:
            return
        refs = state["history_copy_refs"].get(sel[0], ())
        query = hist_filter.get().strip().casefold()
        reference = next((ref for ref in refs if ref.casefold() == query), refs[0] if refs else None)
        if reference:
            root.clipboard_clear()
            root.clipboard_append(reference)
            footer_status.set("照合番号をコピーしました")

    def show_attempt_details():
        sel = hist_table.selection()
        if not sel:
            return
        attempt_id = state["history_attempt_ids"].get(sel[0])
        row = store.attempt(attempt_id) if attempt_id else None
        if row:
            evidence = attempt_evidence(store, attempt_id, row[6])
            messagebox.showinfo(
                "試行の詳細",
                f"状態　{attempt_state(row[6], row[9], row[5])}（{row[6]}）\n照合番号　{row[1] or '未設定'}\n"
                f"試行ID　{row[0]}\n操作　{labelled(ATTEMPT_ACTIONS, row[5])}"
                f"{attempt_notes(store, attempt_id)}\n"
                f"{attempt_counts(row[7], row[8], detail=True)}"
                f"処理結果　{labelled(EFFECTS, row[9]) if row[9] else '未確定'}"
                + (f"\n照合結果　{labelled(RESOLUTIONS, row[10])}" if row[10] else "")
                + ("\n\n送信は拒否されました．再送せず，履歴DBを確認してください．"
                   if row[6] == "HISTORY_PENDING" and row[9] == "none"
                   else f"\n\n{RECOVERY[row[6]]}" if row[6] in RECOVERY else "")
                + evidence,
                parent=root,
            )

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

    def toggle_pause():
        editor = state["editor"]
        if editor is not None and editor.is_dirty() and not resolve_editor_draft("自動実行の一時停止・再開"):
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

    hist_filter.trace_add("write", lambda *_: load_history_page(reset=True))
    hist_status_combo.bind("<<ComboboxSelected>>", lambda _e: load_history_page(reset=True))
    history_more.configure(command=load_history_page)
    hist_table.bind("<<TreeviewSelect>>", on_hist_select)
    attempt_details.configure(command=show_attempt_details)
    copy_reference.configure(command=copy_attempt_reference)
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
        if not resolve_editor_draft("管理画面の終了"):
            return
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
