"""Human-controlled access settings shared by management and write review UIs."""

import time
import tkinter as tk
from tkinter import messagebox, ttk

from . import access, access_scopes, task_shell
from . import review_style as ui
from .review_style import ThreadWorker

ACTIONS, READS, STATES, ALWAYS_REVIEWED, states = (
    access.ACTIONS,
    access.READS,
    access.STATES,
    access.ALWAYS_REVIEWED,
    access.states,
)
LABELS = {**READS, **ACTIONS}
DURATIONS = {"1日": 1, "7日": 7, "30日": 30, "無期限": 0}


def duration_hint_text(choice):
    """What the chosen expiry does, stated as its result for the person."""
    if choice == "既存の期限を維持":
        return (
            "すでに許可している操作の期限は変わりません．新しく許可する操作は30日で切れます．"
            "期限が切れると，その操作は毎回確認に戻ります．"
        )
    if choice == "無期限":
        return "この画面で「許可」を選んだ操作は，取り消すまで確認なしで実行します．"
    return (
        f"この画面で「許可」を選んだ操作は{choice}で切れ，その後は毎回確認に戻ります．"
        "すでに許可している操作を延長するには，その操作の「許可」を選び直してください．"
    )


def duration_short_hint(choice):
    """Compact one-line summary for the expiry choice; full detail stays in the tooltip."""
    if choice == "既存の期限を維持":
        return "新規許可は30日で期限切れ"
    if choice == "無期限":
        return "取り消すまで有効"
    return "選び直した「許可」に適用"


def parse_numeric_header_range(row_text, first_col_text, last_col_text=""):
    """Return (row, first_column, last_column) from 1-based ASCII integer strings."""
    raw_row = row_text.strip()
    raw_first = first_col_text.strip()
    raw_last = last_col_text.strip() or raw_first
    if not raw_row or not raw_first:
        raise ValueError("行番号と開始列を1以上の半角整数で入力してください．")
    for text in (raw_row, raw_first, raw_last):
        if not text.isascii() or not text.isdigit():
            raise ValueError("行番号と列番号は1以上の半角整数で入力してください．")
    row, first, last = int(raw_row), int(raw_first), int(raw_last)
    if row < 1 or first < 1 or last < 1:
        raise ValueError("行番号と列番号は1以上で指定してください．")
    if first > last:
        raise ValueError("開始列は終了列以下にしてください．")
    if last > access_scopes.MAX_COLUMN:
        raise ValueError(f"列番号は {access_scopes.MAX_COLUMN} 以下で指定してください．")
    return row, first, last


def resolve_header_scope_input(*, input_mode, tab, a1_text="", row_text="", first_col_text="", last_col_text=""):
    """Parse and bounds-check one header-range input against *tab*."""
    if tab is None:
        raise ValueError("タブ一覧が読み込まれていません．「タブ名を取得」を押して対象タブを選んでください．")
    if input_mode == "numeric":
        row, first, last = parse_numeric_header_range(row_text, first_col_text, last_col_text)
    elif input_mode == "a1":
        row, first, last = access_scopes.parse_header_range(a1_text)
    else:
        raise ValueError("入力方法を確認してください．")
    if row > tab["rows"] or last > tab["columns"]:
        raise ValueError(f"指定範囲が「{tab['name']}」の大きさ（{tab['rows']}行×{tab['columns']}列）を超えています．")
    return tab["id"], row, first, last


def header_scope_interpretation(tab, row, first, last):
    """Human-readable description of a resolved single-row header scope."""
    first_label = access_scopes.column_label(first)
    last_label = access_scopes.column_label(last)
    if first == last:
        return f"「{tab['name']}」（タブID {tab['id']}）の {row} 行目・{first} 列目（{first_label} 列 / {first_label}{row}）"
    return (
        f"「{tab['name']}」（タブID {tab['id']}）の {row} 行目・{first}〜{last} 列目"
        f"（{first_label} 列〜{last_label} 列 / {first_label}{row}:{last_label}{row}）"
    )


def scope_add_ready(resolved, confirmed_target):
    """Only allow adding a continuous disclosure range once this exact target is confirmed."""
    return resolved is not None and confirmed_target == resolved


def expiry(duration):
    days = DURATIONS[duration]
    return int(time.time()) + days * 86400 if days else 0


def date(seconds):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(seconds))


DISCLOSURE_LIMITED = "シート名や文字を伏せる"
DISCLOSURE_FULL = "シート名や文字も共有する"


def _disclosure_label(level):
    return DISCLOSURE_FULL if level == "full" else DISCLOSURE_LIMITED


def _disclosure_code(label):
    return "full" if label == DISCLOSURE_FULL else "limited"


def scope_dialog_unsaved_items(
    initial_headers,
    current_headers,
    initial_appends,
    current_appends,
    *,
    range_text="",
    row_text="",
    first_col_text="",
    last_col_text="",
):
    """Return labels of scope-dialog edits that closing without applying would discard."""
    changed = task_shell.selection_differs(set(initial_headers), set(current_headers)) or task_shell.selection_differs(
        set(initial_appends), set(current_appends)
    )
    has_text = any(text.strip() for text in (range_text, row_text, first_col_text, last_col_text))
    return task_shell.unsaved_items(selection_changed=changed, input_text="1" if has_text else "")


def permissions_dialog_unsaved_items(dirty):
    """Return labels of permission-dialog edits that closing without saving would discard."""
    return task_shell.unsaved_items(selection_changed=bool(dirty))


def _shown_mode(action, mode, until, *, now=None):
    """The mode a rule row actually displays, including expiry and always-reviewed actions."""
    current = time.time() if now is None else now
    if until and until <= current:
        return "確認"
    if action in ALWAYS_REVIEWED and mode == "許可":
        return "確認"
    return mode


def _loaded_modes(rules, *, now=None):
    current = time.time() if now is None else now
    return {action: _shown_mode(action, *rules.get(action, ("確認", 0)), now=current) for action in LABELS}


def edit_scopes_dialog(
    parent,
    book,
    header_values,
    append_values,
    *,
    cached_tabs=None,
    auto_load=True,
    on_tabs_loaded=None,
    structure_auto_full=False,
):
    """Modal dialog to edit auto-allowed header ranges and append tabs.

    Returns (headers_set, appends_set, tab_names_dict) if saved, or None if
    cancelled. Registered ranges follow the structure auto approval for tab
    names; ``structure_auto_full`` only selects the current value shown.
    """
    initial_headers = frozenset(header_values)
    initial_appends = frozenset(append_values)
    scope_headers = set(initial_headers)
    scope_appends = set(initial_appends)
    scope = ui.modal_dialog(parent, name="scope_dialog", title="範囲ごとの許可")
    ui.fit_window(scope, 700, 560, min_width=640, min_height=480)

    outer = ttk.Frame(scope, padding=16)
    outer.pack(fill="both", expand=True)

    # Pack footer first so buttons stay reachable at minimum size.
    footer = ttk.Frame(outer)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    ui.divider(outer, side="bottom", pady=(8, 0))

    ttk.Label(outer, text="確認なしで取得・追記できる範囲", style="Subtitle.TLabel").pack(anchor="w")
    header_hint = ttk.Label(
        outer,
        text="登録した行範囲は確認なしでセル値が渡ります．",
        style="Hint.TLabel",
        wraplength=ui.px(outer, 600),
    )
    header_hint.pack(anchor="w", pady=(2, 8))
    ui.wrap_to(header_hint, outer, 40)
    ui.tooltip(
        header_hint,
        "許可はタブIDで保存するため，タブ名の変更後も同じタブに適用されます．"
        "見出し行かどうかに関わらず，指定した位置の現在値が確認なしで渡ります．",
    )

    tabs = {tab["id"]: tab for tab in cached_tabs or ()}
    scope_names = {}

    rows: dict[str, tuple] = {}
    result = None
    state = {"resolved": None, "confirmed": None}

    table_frame = ttk.Frame(outer)
    tree = ui.treeview(
        table_frame,
        (
            ("type", "操作", 205, False),
            ("target", "タブと範囲", 390, True),
        ),
        name="scope_tree",
        height=4,
        scroll="y",
    )

    table_actions = ttk.Frame(outer)

    def tab_label(gid):
        tab = tabs.get(gid)
        return f"{tab['name']}（タブID {gid}）" if tab else f"タブ名未取得（タブID {gid}）"

    def refresh_scopes():
        tree.delete(*tree.get_children())
        rows.clear()
        for gid, row, first, last in sorted(scope_headers):
            key = tree.insert(
                "",
                "end",
                values=(
                    "登録した範囲を確認なしで取得",
                    f"{tab_label(gid)}　{access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row}",
                ),
            )
            rows[key] = ("header", (gid, row, first, last))
        for gid in sorted(scope_appends):
            key = tree.insert("", "end", values=("末尾への追記", tab_label(gid)))
            rows[key] = ("append", gid)

    def selected_tab():
        selected = tab_var.get()
        for gid, tab in tabs.items():
            if selected == tab_label(gid):
                return tab
        return None

    def selected_gid():
        tab = selected_tab()
        if tab is None:
            raise ValueError("タブ一覧が読み込まれていません．「タブ名を取得」を押して対象タブを選んでください．")
        return tab["id"], tab

    def apply_loaded_tabs(loaded):
        tabs.clear()
        tabs.update({tab["id"]: tab for tab in loaded})
        scope_names.update({tab["id"]: tab["name"] for tab in loaded})
        labels = [tab_label(gid) for gid in tabs]
        tab_choice.configure(values=labels)
        if labels and tab_var.get() not in labels:
            tab_var.set(labels[0])
        if on_tabs_loaded is not None:
            on_tabs_loaded(loaded)
        refresh_scopes()
        update_interpretation()

    worker = ThreadWorker(scope, interval_ms=60)
    after_ids = {"load": None}

    def load_tabs():
        after_ids["load"] = None
        if not scope.winfo_exists() or load_button.instate(["disabled"]):
            return
        load_button.configure(state="disabled")
        load_status.set("Googleからタブ一覧を読み込んでいます…")
        worker.submit(lambda: access_scopes.fetch_tabs(book), finish_tab_fetch)

    def finish_tab_fetch(loaded, error):
        if not scope.winfo_exists():
            return
        load_button.configure(state="normal")
        if error:
            load_status.set("タブ一覧を取得できません．接続と共有権限を確認して再取得してください．")
            return
        if not loaded:
            load_status.set("タブ情報がありません．")
            return
        apply_loaded_tabs(loaded)
        load_status.set(f"{len(loaded)} 個のタブを取得しました．")

    def _cancel_timers(event=None):
        if event is not None and event.widget is not scope:
            return
        for key, aid in list(after_ids.items()):
            if aid is not None:
                ui.cancel_after(scope, aid)
                after_ids[key] = None

    scope.bind("<Destroy>", _cancel_timers, add="+")

    load_row = ttk.Frame(outer)
    load_button = ttk.Button(load_row, name="scope_load", text="タブ名を取得", command=load_tabs)
    load_button.pack(side="left")
    initial_status = (
        f"{len(tabs)} 個のタブを読み込み済みです．"
        if tabs
        else "タブ一覧を自動で読み込みます．"
        if auto_load
        else "「タブ名を取得」でGoogleからタブ一覧を読み込みます．"
    )
    load_status = tk.StringVar(scope, value=initial_status)
    ttk.Label(load_row, textvariable=load_status, style="Hint.TLabel", wraplength=ui.px(load_row, 500)).pack(
        side="left", padx=8
    )

    tab_row = ttk.Frame(outer)
    ttk.Label(tab_row, text="対象タブ").pack(side="left")
    tab_var = tk.StringVar(scope)
    tab_choice = ttk.Combobox(tab_row, name="scope_tab", textvariable=tab_var, state="readonly", width=34)
    tab_choice.pack(side="left", fill="x", expand=True, padx=(8, 8))
    append_button = ttk.Button(tab_row, name="scope_append", text="このタブへの追記を許可")
    append_button.pack(side="right")
    ui.tooltip(append_button, "選んだタブの末尾へ確認なしで追記できる範囲として追加します．")

    range_box = ttk.LabelFrame(outer, text="行範囲の追加", padding=(10, 6))
    input_row = ttk.Frame(range_box)
    input_row.pack(fill="x")
    input_mode = tk.StringVar(scope, value="a1")
    mode_group, mode_buttons = ui.segmented_choice(
        input_row,
        input_mode,
        (("A1形式", "a1"), ("数値で指定", "numeric")),
        name="scope_input_mode",
    )
    mode_group.pack(side="left")
    ui.tooltip(mode_buttons["numeric"], "行番号と列番号（A列=1，B列=2，…）を半角整数で入力します．")
    ui.tooltip(mode_buttons["a1"], "例：B42:D42 のように1行分の範囲をA1形式で入力します．")

    numeric_fields = ttk.Frame(input_row)
    row_var = tk.StringVar(scope)
    first_col_var = tk.StringVar(scope)
    last_col_var = tk.StringVar(scope)
    ttk.Label(numeric_fields, text="行").pack(side="left", padx=(10, 4))
    row_entry = ttk.Entry(numeric_fields, name="scope_row", textvariable=row_var, width=6)
    row_entry.pack(side="left")
    ttk.Label(numeric_fields, text="開始列").pack(side="left", padx=(8, 4))
    first_col_entry = ttk.Entry(numeric_fields, name="scope_col_start", textvariable=first_col_var, width=5)
    first_col_entry.pack(side="left")
    ttk.Label(numeric_fields, text="終了列").pack(side="left", padx=(8, 4))
    last_col_entry = ttk.Entry(numeric_fields, name="scope_col_end", textvariable=last_col_var, width=5)
    last_col_entry.pack(side="left")
    ui.tooltip(first_col_entry, "A列は1，B列は2，…のように半角の数字で指定します．")
    ui.tooltip(last_col_entry, "1列だけ指定するときは空欄でも構いません．")

    a1_fields = ttk.Frame(input_row)
    range_var = tk.StringVar(scope)
    ttk.Label(a1_fields, text="範囲").pack(side="left", padx=(10, 4))
    range_entry = ttk.Entry(a1_fields, name="scope_range", textvariable=range_var, width=20)
    range_entry.pack(side="left", fill="x", expand=True)
    ui.tooltip(range_entry, "例：B42:D42（1行分のみ）．入力後，解釈を確認して追加します．")

    preview_var = tk.StringVar(scope, value="")
    preview_label = ttk.Label(
        range_box,
        name="scope_preview",
        textvariable=preview_var,
        style="Hint.TLabel",
        wraplength=ui.px(range_box, 600),
        justify="left",
    )
    preview_label.pack(anchor="w", pady=(6, 4))
    ui.wrap_to(preview_label, range_box, 28)

    confirm_row = ttk.Frame(range_box)
    confirm_row.pack(fill="x")
    confirm_var = tk.BooleanVar(scope, value=False)
    confirm_check = ttk.Checkbutton(
        confirm_row,
        name="scope_confirm",
        text="解釈を確認した",
        variable=confirm_var,
        state="disabled",
    )
    confirm_check.pack(side="left")
    ui.tooltip(confirm_check, "上の解釈が意図した範囲か確かめてからチェックを入れます．入力を変えると外れます．")
    add_button = ttk.Button(confirm_row, name="scope_add", text="行範囲を追加", state="disabled")
    add_button.pack(side="right")

    def sync_add_button():
        ready = scope_add_ready(state["resolved"], state["confirmed"])
        add_button.configure(state="normal" if ready else "disabled")

    def update_interpretation(*_args):
        mode = input_mode.get()
        if mode == "numeric":
            if a1_fields.winfo_manager():
                a1_fields.pack_forget()
            if not numeric_fields.winfo_manager():
                numeric_fields.pack(side="left", fill="x", expand=True)
            has_any = any(v.strip() for v in (row_var.get(), first_col_var.get(), last_col_var.get()))
        else:
            if numeric_fields.winfo_manager():
                numeric_fields.pack_forget()
            if not a1_fields.winfo_manager():
                a1_fields.pack(side="left", fill="x", expand=True)
            has_any = bool(range_var.get().strip())

        tab = selected_tab()
        if tab is None:
            state["resolved"] = None
            state["confirmed"] = None
            confirm_var.set(False)
            confirm_check.configure(state="disabled")
            preview_var.set("タブ一覧を読み込むと範囲を指定できます．")
            preview_label.configure(style="Hint.TLabel")
            sync_add_button()
            return

        if not has_any:
            state["resolved"] = None
            state["confirmed"] = None
            confirm_var.set(False)
            confirm_check.configure(state="disabled")
            if not preview_var.get().startswith("追加しました："):
                preview_var.set("範囲を入力すると，ここに解釈結果が表示されます．")
                preview_label.configure(style="Hint.TLabel")
            sync_add_button()
            return

        try:
            resolved = resolve_header_scope_input(
                input_mode=mode,
                tab=tab,
                a1_text=range_var.get(),
                row_text=row_var.get(),
                first_col_text=first_col_var.get(),
                last_col_text=last_col_var.get(),
            )
        except ValueError as exc:
            state["resolved"] = None
            state["confirmed"] = None
            confirm_var.set(False)
            confirm_check.configure(state="disabled")
            preview_var.set(str(exc))
            preview_label.configure(style="ExpiryWarn.TLabel")
            sync_add_button()
            return

        if state["confirmed"] != resolved:
            state["confirmed"] = None
            confirm_var.set(False)
        state["resolved"] = resolved
        confirm_check.configure(state="normal")
        _gid, row_num, first_col, last_col = resolved
        preview_var.set("解釈：" + header_scope_interpretation(tab, row_num, first_col, last_col))
        preview_label.configure(style="Strong.TLabel")
        sync_add_button()

    def on_confirm_toggle():
        if confirm_var.get() and state["resolved"] is not None:
            state["confirmed"] = state["resolved"]
        else:
            state["confirmed"] = None
            confirm_var.set(False)
        sync_add_button()

    def add_header(_event=None):
        update_interpretation()
        resolved = state["resolved"]
        if not scope_add_ready(resolved, state["confirmed"]):
            if resolved is not None:
                messagebox.showinfo(
                    "解釈を確認してください",
                    "上の解釈結果を確認し，「解釈を確認した」にチェックを入れてから追加してください．",
                    parent=scope,
                )
            elif any(v.strip() for v in (range_var.get(), row_var.get(), first_col_var.get(), last_col_var.get())):
                messagebox.showerror("範囲を確認してください", preview_var.get(), parent=scope)
            return
        tab = selected_tab()
        gid, row_num, first_col, last_col = resolved
        scope_headers.add(resolved)
        refresh_scopes()
        state["resolved"] = None
        state["confirmed"] = None
        confirm_var.set(False)
        range_var.set("")
        row_var.set("")
        first_col_var.set("")
        last_col_var.set("")
        tab_note = "渡す" if structure_auto_full else "伏せる"
        preview_var.set(
            f"追加しました：{header_scope_interpretation(tab, row_num, first_col, last_col)}（タブ名は現在：{tab_note}）"
        )
        preview_label.configure(style="Ok.TLabel")
        update_interpretation()

    def add_append():
        try:
            gid, _tab = selected_gid()
        except ValueError as exc:
            messagebox.showerror("対象タブを選んでください", str(exc), parent=scope)
            return
        scope_appends.add(gid)
        refresh_scopes()

    def remove_scopes(items):
        for item in items:
            if item in rows:
                kind, value = rows[item]
                (scope_headers if kind == "header" else scope_appends).discard(value)
        refresh_scopes()

    confirm_check.configure(command=on_confirm_toggle)
    add_button.configure(command=add_header)
    append_button.configure(command=add_append)
    remove_button = ttk.Button(
        table_actions, name="scope_remove", text="選択した許可を削除", command=lambda: remove_scopes(tree.selection())
    )
    remove_button.pack(side="right")

    for var in (tab_var, input_mode, row_var, first_col_var, last_col_var, range_var):
        var.trace_add("write", update_interpretation)
    for entry in (row_entry, first_col_entry, last_col_entry, range_entry):
        entry.bind("<Return>", add_header)

    tab_name_hint = ttk.Label(
        outer,
        text="タブ名は構造の自動承認に従います（現在：" + ("渡す" if structure_auto_full else "伏せる") + "）．",
        style="Hint.TLabel",
        wraplength=ui.px(outer, 600),
    )
    ui.wrap_to(tab_name_hint, outer, 40)
    ui.tooltip(
        tab_name_hint,
        "構造と数式の取得が実効で「許可」かつ「自動承認する内容」が「シート名や文字も共有する」のときだけ"
        "実際のタブ名が渡り，それ以外では仮名になります．",
    )
    # Pack fixed controls from the bottom before the expanding table so none clip at minimum height.
    tab_name_hint.pack(side="bottom", anchor="w", pady=(8, 0))
    range_box.pack(side="bottom", fill="x", pady=(6, 0))
    tab_row.pack(side="bottom", fill="x", pady=(6, 0))
    load_row.pack(side="bottom", fill="x", pady=(6, 0))
    table_actions.pack(side="bottom", fill="x", pady=(4, 0))
    table_frame.pack(fill="both", expand=True)

    if tabs:
        apply_loaded_tabs(list(tabs.values()))
    else:
        refresh_scopes()
        update_interpretation()
        if auto_load:
            after_ids["load"] = ui.schedule_debounced(scope, after_ids["load"], 40, load_tabs)

    committed = False
    closing = False

    def confirm_discard_close():
        if committed or not scope.winfo_exists():
            return True
        items = scope_dialog_unsaved_items(
            initial_headers,
            scope_headers,
            initial_appends,
            scope_appends,
            range_text=range_entry.get(),
            row_text=row_var.get(),
            first_col_text=first_col_var.get(),
            last_col_text=last_col_var.get(),
        )
        return task_shell.confirm_discard(scope, items, title="入力を破棄")

    def request_close():
        nonlocal closing
        if closing:
            return
        closing = True
        try:
            if not confirm_discard_close():
                return
            scope.destroy()
        finally:
            closing = False

    def save_scopes():
        nonlocal result, committed
        result = (scope_headers, scope_appends, scope_names)
        committed = True
        scope.destroy()

    ttk.Button(footer, name="scope_cancel", text="キャンセル", command=request_close).pack(side="left")
    apply_button = ttk.Button(
        footer, name="scope_apply", text="下書きに反映", style="Primary.TButton", command=save_scopes
    )
    apply_button.pack(side="right")
    footer_hint = ttk.Label(
        footer,
        text="親画面で保存するまで未反映",
        style="Hint.TLabel",
        wraplength=ui.px(footer, 380),
    )
    footer_hint.pack(side="left", fill="x", expand=True, padx=(10, 10))
    ui.wrap_to(footer_hint, footer, 230)
    ui.tooltip(apply_button, "「下書きに反映」は親画面の下書きを更新します．親画面で保存するまで許可は変わりません．")
    scope.protocol("WM_DELETE_WINDOW", request_close)
    # Keep keyboard focus (and thus Esc) in this dialog; otherwise Esc
    # reaches the parent window's binding and closes that screen instead.
    ui.activate_modal(scope, on_escape=lambda _e: request_close(), guard_modal_child=True, focus=scope)
    parent.wait_window(scope)
    return result


class PermissionEditor(ttk.Frame):
    """Reusable permission, disclosure and scope editor (embeddable or inside a modal dialog)."""

    def __init__(
        self,
        parent,
        book,
        rules,
        *,
        future=False,
        store=None,
        title="",
        cached_tabs=None,
        on_tabs_loaded=None,
        on_saved=None,
        on_cancel=None,
        on_reset=None,
        embedded=False,
        confirm_before_save=True,
        auto_load_scopes=True,
    ):
        super().__init__(parent)
        self.book = book
        self.future = future
        self.store = store
        self.title = title or (store.book_title(book) if store is not None else "")
        self.cached_tabs = list(cached_tabs) if cached_tabs else []
        self.on_tabs_loaded = on_tabs_loaded
        self.on_saved = on_saved
        self.on_cancel = on_cancel
        self.on_reset = on_reset
        self.embedded = embedded
        self.confirm_before_save = confirm_before_save
        self.auto_load_scopes = auto_load_scopes
        self.scope_names = {t["id"]: t["name"] for t in self.cached_tabs}
        self.result = {}
        self.conflict_snapshot = None
        self.rule_touched = set()
        self.expiry_labels = {}

        self.policy_snapshot = None
        if store is None:
            self.rules = dict(rules)
            self._rule_modes = _loaded_modes(self.rules)
        else:
            self._load_policy()

        self.auto_disclosure_choice = None
        self.auto_disclosure_control = None
        self.auto_disclosure_buttons = {}
        self.disclosure_hint = None
        self.scope_summary_var = None
        self.controls = {}
        self.rule_controls = {}
        self.rule_buttons = {}
        self.rule_checks = {}
        self.always_reviewed_vars = {}
        self.always_reviewed_labels = {}
        self.duration_control = None
        self.duration_buttons = {}
        self.status_var = tk.StringVar(self, value="")
        self._build()

    def _load_policy(self):
        # Keep exactly one immutable baseline; only the editable scopes need copies.
        base = self.policy_snapshot = self.store.snapshot_policy(self.book)
        self.rules = base.rule_map()
        self.header_values = set(base.header_ranges)
        self.append_values = set(base.append_tabs)

    def _baseline_mode(self, action):
        if self.policy_snapshot is not None:
            return self.policy_snapshot.mode(action)
        modes = getattr(self, "_rule_modes", None)
        if modes is None:
            modes = self._rule_modes = _loaded_modes(self.rules)
        return modes.get(action, "確認")

    def _build(self):
        # Footer packed first so action buttons are always visible regardless of window height.
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(self, side="bottom", pady=(8, 0))

        self.status_box = ttk.Frame(self, padding=(0, 0))
        self.status_label = ttk.Label(
            self.status_box, textvariable=self.status_var, style="Hint.TLabel", wraplength=ui.px(self.status_box, 540)
        )
        self.status_label.pack(anchor="w")
        ui.wrap_to(self.status_label, self.status_box, 24)
        self.status_var.trace_add("write", self._sync_status_style)

        if not self.embedded:
            ttk.Button(footer, name="permissions_cancel", text="キャンセル", command=self._cancel).pack(side="left")
        else:
            ttk.Button(footer, text="変更を戻す", command=self.reset_draft).pack(side="left")
            self.conflict_button = ttk.Button(
                footer, text="競合の内容", command=self.show_conflict_details, state="disabled"
            )
            self.conflict_button.pack(side="left", padx=6)
        if not self.future:
            ttk.Button(
                footer, text="許可をすべて取り消す", style="Danger.TButton", command=lambda: self.save(True)
            ).pack(side="left", padx=6)
        save_label = "変更を保存" if self.embedded else "設定を確認"
        self.save_button = ttk.Button(
            footer, name="permissions_save", text=save_label, command=self.save, style="Primary.TButton"
        )
        self.save_button.pack(side="right")

        scroller = ui.ScrollableFrame(self)
        scroller.pack(side="top", fill="both", expand=True)
        self.scroller = scroller
        box = scroller.inner

        # Header card
        header = ttk.Frame(box, style="Card.TFrame", padding=(12, 10))
        header.pack(fill="x", pady=(0, 10))
        if self.embedded:
            # The list beside or above names the same file; keep this card to one row.
            header.configure(padding=(12, 4))
        self.title_var = tk.StringVar(self, value=self.title or f"スプレッドシートID　{self.book}")
        self.subtitle_var = tk.StringVar(self, value=f"スプレッドシートID　{self.book}" if self.title else "")
        title_label = ttk.Label(
            header, textvariable=self.title_var, style="CardStrong.TLabel", wraplength=ui.px(header, 540)
        )
        title_label.pack(**({"side": "left"} if self.embedded else {"anchor": "w"}))
        self.subtitle_label = ttk.Label(
            header, textvariable=self.subtitle_var, style="CardHint.TLabel", wraplength=ui.px(header, 540)
        )
        if self.title and not self.embedded:
            self.subtitle_label.pack(anchor="w", pady=(2, 0))
        notice = ttk.Label(
            header,
            text="全案件に共通の設定です．禁止が1つでもある依頼は実行しません．",
            style="CardHint.TLabel",
            wraplength=ui.px(header, 540),
        )
        ui.tooltip(notice, "数式入力・上書き・削除・任意セルの値・GASの共有／変更は毎回人が確認します．")
        if self.embedded:
            notice.pack(side="right")
            ui.tooltip(title_label, lambda: f"スプレッドシートID　{self.book}")
            ui.wrap_to(title_label, header, 40 + notice.winfo_reqwidth())
        else:
            notice.pack(anchor="w", pady=(4, 0))
            for label in (title_label, self.subtitle_label, notice):
                ui.wrap_to(label, header, 28)

        # Scopes section (auto-disclosure is nested directly under the structure row)
        if self.store is not None:
            scope_box = ttk.LabelFrame(box, text="確認なしで取得・追記できる範囲", padding=(12, 8))
            scope_box.pack(fill="x", pady=(0, 10))
            scope_row = ttk.Frame(scope_box)
            scope_row.pack(fill="x")
            self.scope_summary_var = tk.StringVar(self)
            ttk.Label(scope_row, textvariable=self.scope_summary_var).pack(side="left")
            scope_button = ttk.Button(
                scope_row, name="edit_scopes", text="取得・追記できる範囲を設定", command=self.edit_scopes
            )
            scope_button.pack(side="right")
            ui.tooltip(scope_button, "確認なしで取得する行範囲や，末尾への追記を許可するタブを登録します．")
            self.scope_detail_var = tk.StringVar(self)
            scope_detail = ttk.Label(
                scope_box,
                textvariable=self.scope_detail_var,
                style="Hint.TLabel",
                wraplength=ui.px(scope_box, 530),
                justify="left",
            )
            scope_detail.pack(anchor="w", pady=(4, 0))
            ui.wrap_to(scope_detail, scope_box, 28)
            self._refresh_scope_summary()

        # Permissions section (READS then ACTIONS — order preserved for compatibility)
        read_box = ttk.LabelFrame(box, text="読み取り", padding=(12, 8))
        read_box.pack(fill="x", pady=(0, 10))
        write_box = ttk.LabelFrame(box, text="書き込み", padding=(12, 8))
        write_box.pack(fill="x", pady=(0, 10))

        self._structure_row = None
        self.auto_disclosure_panel = None
        for action, label in LABELS.items():
            parent_box = read_box if action in READS else write_box
            mode = self._baseline_mode(action)
            choices = states(action)
            locked = self.store is None and action in {"header", "append"}
            if locked and mode != "許可":
                choices = tuple(value for value in choices if value != "許可")
            row = ttk.Frame(parent_box)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label).pack(side="left")
            var = tk.StringVar(self, value=mode)
            if action in ALWAYS_REVIEWED:
                denied = mode == "禁止"
                deny_var = tk.BooleanVar(self, value=denied)
                group = ttk.Frame(row, name=f"rule_{action}")
                state_label = ttk.Label(
                    group,
                    text="受け付けない" if denied else "毎回確認",
                    style="Hint.TLabel",
                    foreground=ui.DANGER_FG if denied else ui.MUTED,
                    width=12,
                    anchor="e",
                )
                state_label.pack(side="left", padx=(0, 8))
                checkbox = ttk.Checkbutton(
                    group,
                    text="禁止する",
                    variable=deny_var,
                    command=lambda name=action: self._on_always_reviewed_toggled(name),
                )
                checkbox.pack(side="left")
                group.pack(side="right")
                self.always_reviewed_vars[action] = deny_var
                self.always_reviewed_labels[action] = state_label
                self.rule_checks[action] = checkbox
                var.trace_add("write", lambda *_args, name=action: self._sync_always_reviewed(name))
            else:
                group, buttons = ui.segmented_choice(
                    row,
                    var,
                    choices,
                    command=lambda name=action: self._on_rule_selected(name),
                    name=f"rule_{action}",
                    danger=("禁止",),
                )
                if locked:
                    for button in buttons.values():
                        button.configure(state="disabled")
                group.pack(side="right")
                self.rule_buttons[action] = buttons
            self.expiry_labels[action] = ttk.Label(row, style="Hint.TLabel")
            self.controls[action] = var
            self.rule_controls[action] = group
            if action == "structure" and self.store is not None and not self.future:
                self._structure_row = row
                panel = self.auto_disclosure_panel = ttk.Frame(parent_box, padding=(20, 4, 0, 6))
                auto_row = ttk.Frame(panel)
                auto_row.pack(fill="x")
                ttk.Label(auto_row, text="自動承認する内容", style="Hint.TLabel").pack(side="left")
                self.auto_disclosure_choice = tk.StringVar(self, value=_disclosure_label(self.policy_snapshot.auto))
                self.auto_disclosure_control, self.auto_disclosure_buttons = ui.segmented_choice(
                    auto_row,
                    self.auto_disclosure_choice,
                    (DISCLOSURE_LIMITED, DISCLOSURE_FULL),
                    command=self._sync_disclosure_ui,
                    name="auto_disclosure_control",
                )
                self.auto_disclosure_control.pack(side="right")
                self.disclosure_hint = ttk.Label(panel, style="Hint.TLabel", wraplength=ui.px(panel, 510))
                self.disclosure_hint.pack(anchor="w", pady=(4, 0))
                ui.wrap_to(self.disclosure_hint, panel, 28)
                ui.tooltip(self.disclosure_hint, "通常のセル値は含めません．構造と数式の取得だけに適用します．")
        self._show_expiries()
        self._sync_disclosure_ui()

        # Duration row
        dur_box = ttk.Frame(box)
        dur_box.pack(fill="x", pady=(2, 2))
        dur_label = ttk.Label(dur_box, text="許可の有効期限")
        dur_label.pack(side="left")
        self.duration = tk.StringVar(self, value="既存の期限を維持" if self.rules else "30日")
        hint_var = tk.StringVar(self, value=duration_short_hint(self.duration.get()))
        self.duration.trace_add("write", lambda *_: hint_var.set(duration_short_hint(self.duration.get())))
        self.duration_control, self.duration_buttons = ui.segmented_choice(
            dur_box,
            self.duration,
            ("既存の期限を維持", *DURATIONS),
            name="duration_choice",
        )
        self.duration_control.pack(side="right")
        dur_short = ttk.Label(box, textvariable=hint_var, style="Hint.TLabel", wraplength=ui.px(box, 540))
        dur_short.pack(anchor="w", pady=(0, 6))
        ui.wrap_to(dur_short, box, 8)
        full_duration_tip = lambda: duration_hint_text(self.duration.get())
        for tip_widget in (dur_label, dur_short, *self.duration_buttons.values()):
            ui.tooltip(tip_widget, full_duration_tip)

    def _on_always_reviewed_toggled(self, action):
        denied = self.always_reviewed_vars[action].get()
        self.controls[action].set("禁止" if denied else "確認")
        self._on_rule_selected(action)

    def _sync_always_reviewed(self, action):
        if action not in self.always_reviewed_vars:
            return
        denied = self.controls[action].get() == "禁止"
        if self.always_reviewed_vars[action].get() != denied:
            self.always_reviewed_vars[action].set(denied)
        self.always_reviewed_labels[action].configure(
            text="受け付けない" if denied else "毎回確認",
            foreground=ui.DANGER_FG if denied else ui.MUTED,
        )

    def _on_rule_selected(self, action):
        self.rule_touched.add(action)
        if action == "structure":
            self._sync_disclosure_ui()

    def _auto_disclosure_editable(self):
        structure = getattr(self, "controls", {}).get("structure")
        return structure is not None and structure.get() == "許可"

    def _structure_auto_full(self):
        """Whether registered ranges currently show real tab names (display only)."""
        structure = getattr(self, "controls", {}).get("structure")
        if structure is not None:
            if structure.get() != "許可":
                return False
        elif self.policy_snapshot is not None:
            if self.policy_snapshot.mode("structure") != "許可":
                return False
        elif _loaded_modes(self.rules).get("structure") != "許可":
            return False
        if self.auto_disclosure_choice is not None:
            return _disclosure_code(self.auto_disclosure_choice.get()) == "full"
        return self.policy_snapshot is not None and self.policy_snapshot.auto == "full"

    def _sync_disclosure_ui(self, _event=None):
        if self.auto_disclosure_control is None:
            return
        panel = getattr(self, "auto_disclosure_panel", None)
        structure_row = getattr(self, "_structure_row", None)
        if not self._auto_disclosure_editable():
            for button in self.auto_disclosure_buttons.values():
                button.configure(state="disabled")
            if panel is not None and panel.winfo_manager():
                panel.pack_forget()
            self._refresh_scope_summary()
            return
        if panel is not None and not panel.winfo_manager():
            pack_kw = {"fill": "x"}
            if structure_row is not None and structure_row.winfo_exists():
                pack_kw["after"] = structure_row
            panel.pack(**pack_kw)
        for button in self.auto_disclosure_buttons.values():
            button.configure(state="normal")
        if self.disclosure_hint is not None:
            if _disclosure_code(self.auto_disclosure_choice.get()) == "full":
                self.disclosure_hint.configure(text="シート名・数式内の文字列・設定値も渡します．")
            else:
                self.disclosure_hint.configure(text="")
        self._refresh_scope_summary()

    def _refresh_scope_summary(self):
        if self.scope_summary_var is None:
            return
        h_count = len(self.header_values or ())
        a_count = len(self.append_values or ())
        self.scope_summary_var.set(f"指定した行範囲 {h_count} 件　／　追記タブ {a_count} 件")
        lines = []
        for gid, row, first, last in sorted(self.header_values or ())[:3]:
            name = self.scope_names.get(gid, f"タブID {gid}")
            lines.append(
                f"指定した行範囲：{name} {access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row} のセル値が渡ります"
            )
        if h_count > 3:
            lines.append(f"  ほか指定した行範囲 {h_count - 3} 件")
        if h_count:
            lines.append(
                "登録した行範囲のタブ名：構造の自動承認に従う（現在："
                + ("含める" if self._structure_auto_full() else "伏せる")
                + "）"
            )
        for gid in sorted(self.append_values or ())[:3]:
            name = self.scope_names.get(gid, f"タブID {gid}")
            lines.append(f"追記：{name}")
        if a_count > 3:
            lines.append(f"  ほか追記 {a_count - 3} 件")
        self.scope_detail_var.set("\n".join(lines) if lines else "未登録")

    def update_cached_tabs(self, tabs, *, title=None):
        self.cached_tabs = list(tabs)
        self.scope_names.update({t["id"]: t["name"] for t in tabs})
        if title:
            self.title = title
            self.title_var.set(title)
            self.subtitle_var.set(f"スプレッドシートID　{self.book}")
            if not self.embedded and not self.subtitle_label.winfo_manager():
                self.subtitle_label.pack(anchor="w", pady=(2, 0))
        self._refresh_scope_summary()

    def edit_scopes(self):
        updated = edit_scopes_dialog(
            self,
            self.book,
            self.header_values,
            self.append_values,
            cached_tabs=self.cached_tabs,
            auto_load=self.auto_load_scopes,
            on_tabs_loaded=self._handle_tabs_loaded,
            structure_auto_full=self._structure_auto_full(),
        )
        if updated is not None:
            self.header_values, self.append_values, names = updated
            self.scope_names.update(names)
            self._refresh_scope_summary()
            self.status_var.set("範囲の下書きを更新しました．親画面で保存するまで許可は変わりません．")
        toplevel = self.winfo_toplevel()
        if not self.embedded and toplevel.winfo_exists():
            try:
                toplevel.grab_set()
                toplevel.focus_set()
            except tk.TclError:
                pass

    def _handle_tabs_loaded(self, tabs):
        self.update_cached_tabs(tabs)
        if self.on_tabs_loaded is not None:
            self.on_tabs_loaded(tabs)

    def _sync_status_style(self, *_args):
        text = self.status_var.get()
        if not text:
            self.status_box.configure(style="TFrame", padding=(0, 0))
            self.status_label.configure(style="Hint.TLabel")
            if self.status_box.winfo_manager():
                self.status_box.pack_forget()
            return
        if self.conflict_snapshot is not None:
            self.status_box.configure(style="Warn.TFrame", padding=(10, 6))
            self.status_label.configure(style="WarnStrong.TLabel")
        else:
            self.status_box.configure(style="TFrame", padding=(0, 0))
            self.status_label.configure(style="Hint.TLabel")
        if not self.status_box.winfo_manager():
            self.status_box.pack(before=self.scroller, side="bottom", fill="x", pady=(6, 0))

    def _show_expiries(self):
        now = self.policy_snapshot.checked_at if self.policy_snapshot else time.time()
        for action, label in self.expiry_labels.items():
            mode, expires = self.rules.get(action, ("確認", 0))
            if mode != "許可":
                label.configure(text="", style="Hint.TLabel")
                label.pack_forget()
                continue
            text = date(expires) if expires else "無期限"
            expired = bool(expires and expires <= now)
            label.configure(
                text=f"期限切れ（{text}）" if expired else text,
                style="ExpiryWarn.TLabel" if expired else "Hint.TLabel",
            )
            label.pack(side="right", padx=8)

    def reset_draft(self):
        if self.store is not None:
            self._load_policy()
            self._show_expiries()
            self.rule_touched.clear()
            self.conflict_snapshot = None
            if self.embedded:
                self.conflict_button.configure(state="disabled")
            if self.auto_disclosure_choice is not None:
                self.auto_disclosure_choice.set(_disclosure_label(self.policy_snapshot.auto))
            self._refresh_scope_summary()
        for action, control in self.controls.items():
            control.set(self._baseline_mode(action))
        self._sync_disclosure_ui()
        self.duration.set("既存の期限を維持" if self.rules else "30日")
        self.status_var.set("変更を元に戻しました．")
        if self.on_reset is not None:
            self.on_reset()

    def _changed_settings(self):
        """Settings whose current draft value differs from the edit-start snapshot.

        Keys use the names Store.update accepts; an absent key is unchanged,
        so an explicitly emptied scope set appears here as an empty set.
        """
        base = self.policy_snapshot
        changed = {}
        if base is None:
            return changed
        if self.header_values != set(base.header_ranges):
            changed["headers"] = self.header_values
        if self.append_values != set(base.append_tabs):
            changed["append_ids"] = self.append_values
        if self.auto_disclosure_choice is not None and self._auto_disclosure_editable():
            auto = _disclosure_code(self.auto_disclosure_choice.get())
            if auto != base.auto:
                changed["auto_disclosure"] = auto
        return changed

    def _edited(self, action, control):
        return action in self.rule_touched or control.get() != self._baseline_mode(action)

    def is_dirty(self):
        return any(self._edited(*item) for item in self.controls.items()) or bool(self._changed_settings())

    def show_conflict(self, current, *, expired=False):
        self.conflict_snapshot = current
        if self.embedded:
            self.conflict_button.configure(state="normal")
        if expired:
            self.status_var.set(
                "期限が切れた許可は保存していません．延長する操作で「許可」を選び直し，期限を指定してください．"
                "下書きは保持しています．"
            )
            return
        self.status_var.set(
            "この画面を開いた後に，別の画面で設定が保存されたため保存していません．"
            "下書きは保持しています．「競合の内容」で変更点を確認してください．"
        )

    def show_conflict_details(self):
        if self.conflict_snapshot is None:
            return
        base, current = self.policy_snapshot, self.conflict_snapshot
        before, after = base.rule_map(), current.rule_map()
        changes = [name for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]
        details = "変更された許可項目　" + (
            "，".join(LABELS.get(name, name) for name in changes) if changes else "なし"
        )
        if base.auto != current.auto:
            details += f"\n自動承認する内容　{_disclosure_label(base.auto)} → {_disclosure_label(current.auto)}"
        if base.header_ranges != current.header_ranges:
            details += "\n指定した行範囲　変更あり"
        if base.append_tabs != current.append_tabs:
            details += "\n追記対象　変更あり"
        details += "\n\nこの画面の下書きは未保存のまま保持されています．"
        messagebox.showinfo("設定の競合", details, parent=self.winfo_toplevel())

    def _cancel(self):
        if self.on_cancel is not None:
            self.on_cancel()

    def save(self, revoke=False):
        proposed = {}
        for action, control in self.controls.items():
            if self.store is None and action in {"header", "append"}:
                continue
            old, until = original = self.rules.get(action, ("確認", 0))
            if revoke:
                if old != "許可":
                    continue
                mode = "確認"
            elif self._edited(action, control):
                mode = control.get()
            else:
                continue
            if mode == "許可":
                if self.duration.get() in DURATIONS:
                    until = expiry(self.duration.get())
                elif old != "許可" or (until and until <= time.time()):
                    until = expiry("30日")
            else:
                until = 0
            if (mode, until) != original:
                proposed[action] = mode, until

        changed = {} if revoke else self._changed_settings()
        scopes_changed = "headers" in changed or "append_ids" in changed
        if self.store is not None and not revoke:
            for action, scope, error in (
                ("header", self.header_values, "確認なしで取得を許可するには，対象範囲を登録してください．"),
                ("append", self.append_values, "追記を許可するには，対象タブを登録してください．"),
            ):
                if self.controls[action].get() == "許可" and not scope:
                    messagebox.showerror("範囲を指定してください", error, parent=self.winfo_toplevel())
                    return False

        if not proposed and not changed:
            if self.embedded:
                if not revoke and self.duration.get() != ("既存の期限を維持" if self.rules else "30日"):
                    self.status_var.set(
                        "期限だけでは保存しません．延長する操作で「許可」を選び直してから保存してください．"
                    )
                    return True
                if not revoke:
                    self.reset_draft()
                self.status_var.set("変更はありません．")
                return True
            self.result = {}
            if self.on_saved is not None:
                return self.on_saved(self.result) is not False
            return True

        # Confirm on modal dialogs, or when revoking all grants.
        if self.confirm_before_save or revoke:
            lines = [
                f"{LABELS[k]}　{v} " + (date(t) if t else "無期限" if v == "許可" else "")
                for k, (v, t) in proposed.items()
            ]
            header_granted = proposed.get("header", (None,))[0] == "許可"
            if scopes_changed or header_granted:

                def tab_name(gid):
                    return self.scope_names.get(gid, "タブ名未取得")

                if self.header_values:
                    lines.append("指定した行範囲のセル値が渡ります")
                    lines.extend(
                        f"  {tab_name(gid)}（タブID {gid}） {access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row}"
                        for gid, row, first, last in sorted(self.header_values)
                    )
                    lines.append(
                        "登録した行範囲のタブ名　構造の自動承認に従う（現在："
                        + ("含める" if self._structure_auto_full() else "伏せる")
                        + "）"
                    )
                if scopes_changed:
                    lines.append("追記タブ")
                    lines.extend(f"  {tab_name(gid)}（タブID {gid}）" for gid in sorted(self.append_values))
            if "auto_disclosure" in changed:
                lines.append(f"自動承認する内容　{_disclosure_label(changed['auto_disclosure'])}")
            prompt = "今回の適用に成功した後，次の設定を保存しますか？" if self.future else "次の設定を保存しますか？"
            if not messagebox.askyesno(
                "設定の確認", prompt + "\n\n" + "\n".join(lines), parent=self.winfo_toplevel(), default="no"
            ):
                return False

        # The draft is only the edit-start snapshot plus the changed values:
        # an absent key is unchanged, an empty scope set clears every range.
        payload = {}
        if self.policy_snapshot is not None:
            payload["base"] = self.policy_snapshot
        if proposed:
            payload["rules"] = proposed
        payload.update(changed)
        self.result = payload
        if self.on_saved is not None:
            return self.on_saved(payload) is not False
        return True


def permissions(parent, book, rules, *, future=False, store=None, title="", cached_tabs=None, auto_load_scopes=True):
    """Modal dialog wrapper around PermissionEditor (compatible with write review & tests)."""
    dialog = ui.modal_dialog(parent, name="permissions_dialog", title="許可の設定")
    ui.fit_window(dialog, 660, 680, min_width=560, min_height=460)

    box = ttk.Frame(dialog, padding=18)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="このファイルへの依頼の扱い", style="Title.TLabel").pack(anchor="w", pady=(0, 8))

    result = {}
    committed = False
    closing = False

    def saved(payload):
        nonlocal result, committed
        result = payload
        committed = True
        dialog.destroy()

    def confirm_discard_close():
        if committed or not dialog.winfo_exists():
            return True
        return task_shell.confirm_discard(
            dialog,
            permissions_dialog_unsaved_items(editor.is_dirty()),
            title="入力を破棄",
        )

    def request_close():
        nonlocal closing
        if closing:
            return
        closing = True
        try:
            if not confirm_discard_close():
                return
            dialog.destroy()
        finally:
            closing = False

    editor = PermissionEditor(
        box,
        book,
        rules,
        future=future,
        store=store,
        title=title,
        cached_tabs=cached_tabs,
        on_saved=saved,
        on_cancel=request_close,
        embedded=False,
        confirm_before_save=True,
        auto_load_scopes=auto_load_scopes,
    )
    editor.pack(fill="both", expand=True)
    dialog.protocol("WM_DELETE_WINDOW", request_close)
    # Keep keyboard focus (and thus Esc) in this dialog; otherwise Esc
    # reaches the parent window's binding and closes that screen instead.
    ui.activate_modal(dialog, on_escape=lambda _e: request_close(), guard_modal_child=True, focus=dialog)
    parent.wait_window(dialog)
    if store is None:
        return result.get("rules", {})
    return result
