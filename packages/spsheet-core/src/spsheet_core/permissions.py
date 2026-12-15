"""Human-controlled access settings shared by management and write review UIs."""
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from . import access
from . import access_scopes
from . import review_style as ui

ACTIONS, READS, STATES, ALWAYS_REVIEWED, states = (
    access.ACTIONS, access.READS, access.STATES, access.ALWAYS_REVIEWED, access.states
)
LABELS = {**READS, **ACTIONS}
DURATIONS = {"1日": 1, "7日": 7, "30日": 30, "無期限": 0}


def expiry(duration):
    days = DURATIONS[duration]
    return int(time.time()) + days * 86400 if days else 0


def date(seconds):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(seconds))


def _disclosure_label(level):
    return "詳細" if level == "full" else "限定"


def _disclosure_code(label):
    return "full" if label == "詳細" else "limited"


def edit_scopes_dialog(parent, book, header_values, append_values, *, cached_tabs=None,
                       auto_load=True, on_tabs_loaded=None):
    """Modal dialog to edit auto-allowed header ranges and append tabs.

    Returns (headers_set, appends_set, tab_names_dict) if saved, or None if cancelled.
    """
    scope_headers = set(header_values)
    scope_appends = set(append_values)
    scope = tk.Toplevel(parent)
    scope.title("範囲ごとの許可")
    scope.transient(parent.winfo_toplevel())
    ui.fit_window(scope, 700, 560, min_width=640, min_height=480)

    outer = ttk.Frame(scope, padding=16)
    outer.pack(fill="both", expand=True)

    # Pack footer first so buttons stay reachable at minimum size.
    footer = ttk.Frame(outer)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    ui.divider(outer, side="bottom", pady=(8, 0))

    ttk.Label(outer, text="自動取得・追記を許可する範囲", style="Subtitle.TLabel").pack(anchor="w")
    ttk.Label(
        outer,
        text="許可はタブIDで保存するため，タブ名の変更後も対象を特定できます．",
        style="Hint.TLabel", wraplength=640,
    ).pack(anchor="w", pady=(2, 8))

    tabs: dict[int, dict] = {}
    scope_names: dict[int, str] = {}
    if cached_tabs:
        for tab in cached_tabs:
            tabs[tab["id"]] = tab
            scope_names[tab["id"]] = tab["name"]

    rows: dict[str, tuple] = {}
    fetched_tabs = queue.Queue()
    result = None

    table_frame = ttk.Frame(outer)
    table_frame.pack(fill="both", expand=True)
    tree = ttk.Treeview(table_frame, columns=("type", "target"), show="headings", height=7)
    tree.heading("type", text="操作", anchor="w")
    tree.heading("target", text="タブと範囲", anchor="w")
    tree.column("type", width=155, stretch=False)
    tree.column("target", width=440)
    ui.scroll_when_needed(tree)
    tree.pack(side="left", fill="both", expand=True)

    def tab_label(gid):
        tab = tabs.get(gid)
        return f"{tab['name']}（タブID {gid}）" if tab else f"タブ名未取得（タブID {gid}）"

    def refresh_scopes():
        tree.delete(*tree.get_children())
        rows.clear()
        for gid, row, first, last in sorted(scope_headers):
            key = tree.insert("", "end", values=(
                "見出しの自動取得",
                f"{tab_label(gid)}　{access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row}",
            ))
            rows[key] = ("header", (gid, row, first, last))
        for gid in sorted(scope_appends):
            key = tree.insert("", "end", values=("末尾への追記", tab_label(gid)))
            rows[key] = ("append", gid)

    def apply_loaded_tabs(loaded):
        tabs.clear()
        tabs.update({tab["id"]: tab for tab in loaded})
        scope_names.update({tab["id"]: tab["name"] for tab in loaded})
        labels = [f"{tab['name']}（タブID {tab['id']}）" for tab in loaded]
        tab_choice.configure(values=labels)
        if labels and tab_choice.get() not in labels:
            tab_choice.set(labels[0])
        if on_tabs_loaded is not None:
            on_tabs_loaded(loaded)
        refresh_scopes()

    after_ids = {"load": None, "poll": None}

    def load_tabs():
        after_ids["load"] = None
        if not scope.winfo_exists() or load_button.instate(["disabled"]):
            return
        load_button.configure(state="disabled")
        load_status.set("Googleからタブ一覧を読み込んでいます…")

        def fetch():
            try:
                fetched_tabs.put((access_scopes.fetch_tabs(book), None))
            except Exception as exc:
                fetched_tabs.put((None, exc))

        threading.Thread(target=fetch, daemon=True).start()
        after_ids["poll"] = scope.after(60, finish_tab_fetch)

    def finish_tab_fetch():
        after_ids["poll"] = None
        if not scope.winfo_exists():
            return
        try:
            loaded, error = fetched_tabs.get_nowait()
        except queue.Empty:
            after_ids["poll"] = scope.after(60, finish_tab_fetch)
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
                try:
                    scope.after_cancel(aid)
                except tk.TclError:
                    pass
                after_ids[key] = None

    scope.bind("<Destroy>", _cancel_timers, add="+")

    load_row = ttk.Frame(outer)
    load_row.pack(fill="x", pady=(8, 0))
    load_button = ttk.Button(load_row, text="タブ名を取得", command=load_tabs)
    load_button.pack(side="left")
    initial_status = (
        f"{len(tabs)} 個のタブを読み込み済みです．" if tabs
        else "タブ一覧を自動で読み込みます．" if auto_load
        else "「タブ名を取得」でGoogleからタブ一覧を読み込みます．"
    )
    load_status = tk.StringVar(scope, value=initial_status)
    ttk.Label(load_row, textvariable=load_status, style="Hint.TLabel", wraplength=500).pack(side="left", padx=8)

    choices = ttk.Frame(outer)
    choices.pack(fill="x", pady=(10, 0))
    ttk.Label(choices, text="対象タブ").grid(row=0, column=0, sticky="w")
    tab_choice = ttk.Combobox(choices, state="readonly", width=42)
    tab_choice.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(8, 0))
    ttk.Label(choices, text="見出し範囲（A1形式）").grid(row=1, column=0, sticky="w", pady=(7, 0))
    range_entry = ttk.Entry(choices)
    range_entry.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=(7, 0))
    ttk.Label(choices, text="例　B1:D1（Enterで追加）", style="Hint.TLabel").grid(row=2, column=0, sticky="w", pady=(7, 0))

    def selected_gid():
        selected = tab_choice.get()
        for gid, tab in tabs.items():
            if selected == f"{tab['name']}（タブID {gid}）":
                return gid, tab
        raise ValueError("タブ一覧が読み込まれていません．「タブ名を取得」を押して対象タブを選んでください．")

    def add_header(_event=None):
        try:
            gid, tab = selected_gid()
            row, first, last = access_scopes.parse_header_range(range_entry.get())
            if row > tab["rows"] or last > tab["columns"]:
                raise ValueError("指定範囲がタブの行数または列数を超えています．")
        except ValueError as exc:
            messagebox.showerror("範囲を確認してください", str(exc), parent=scope)
            return
        scope_headers.add((gid, row, first, last))
        refresh_scopes()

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

    range_entry.bind("<Return>", add_header)
    ttk.Button(choices, text="見出し範囲を追加", command=add_header).grid(row=1, column=2, pady=(7, 0), sticky="ew")
    ttk.Button(choices, text="このタブへの追記を許可", command=add_append).grid(
        row=2, column=1, sticky="w", padx=(8, 0), pady=(7, 0))
    ttk.Button(choices, text="選択した許可を削除",
               command=lambda: remove_scopes(tree.selection())).grid(row=2, column=2, pady=(7, 0), sticky="ew")
    choices.columnconfigure(1, weight=1)

    if tabs:
        apply_loaded_tabs(list(tabs.values()))
    else:
        refresh_scopes()
        if auto_load:
            after_ids["load"] = scope.after(40, load_tabs)

    def save_scopes():
        nonlocal result
        result = (scope_headers, scope_appends, scope_names)
        scope.destroy()

    ttk.Button(footer, text="キャンセル", command=scope.destroy).pack(side="left")
    ttk.Button(footer, text="保存", style="Primary.TButton", command=save_scopes).pack(side="right")
    scope.bind("<Escape>", lambda _e: scope.destroy())
    scope.grab_set()
    parent.wait_window(scope)
    return result


class PermissionEditor(ttk.Frame):
    """Reusable permission, disclosure and scope editor (embeddable or inside a modal dialog)."""

    def __init__(self, parent, book, rules, *, future=False, store=None, title="",
                 cached_tabs=None, on_tabs_loaded=None, on_saved=None, on_cancel=None,
                 embedded=False, confirm_before_save=True, auto_load_scopes=True):
        super().__init__(parent)
        self.book = book
        self.rules = dict(rules)
        self.future = future
        self.store = store
        self.title = title or (store.book_title(book) if store is not None else "")
        self.cached_tabs = list(cached_tabs) if cached_tabs else []
        self.on_tabs_loaded = on_tabs_loaded
        self.on_saved = on_saved
        self.on_cancel = on_cancel
        self.embedded = embedded
        self.confirm_before_save = confirm_before_save
        self.auto_load_scopes = auto_load_scopes
        self.scope_names = {t["id"]: t["name"] for t in self.cached_tabs}
        self.result = {}
        self.conflict_snapshot = None
        self.rule_touched = set()
        self.expiry_labels = {}

        if store is not None:
            self.policy_snapshot = store.snapshot_policy(book)
            self.rules = {action: (mode, expires) for action, mode, expires in self.policy_snapshot.rules}
            self.original_headers = set(self.policy_snapshot.header_ranges)
            self.header_values = set(self.original_headers)
            self.original_appends = set(self.policy_snapshot.append_tabs)
            self.append_values = set(self.original_appends)
            self.original_disclosure = self.policy_snapshot.ceiling
            self.original_auto_disclosure = self.policy_snapshot.auto
        else:
            self.policy_snapshot = None
            self.original_headers = self.header_values = None
            self.original_appends = self.append_values = None
            self.original_disclosure = None
            self.original_auto_disclosure = None

        self.disclosure_choice = None
        self.auto_disclosure_choice = None
        self.auto_disclosure_control = None
        self.disclosure_hint = None
        self.scope_summary_var = None
        self.controls = {}
        self.status_var = tk.StringVar(self, value="")
        self._build()

    def _build(self):
        # Footer packed first so action buttons are always visible regardless of window height.
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(self, side="bottom", pady=(8, 0))

        self.status_label = ttk.Label(self, textvariable=self.status_var, style="Hint.TLabel", wraplength=540)
        self.status_label.pack(side="bottom", anchor="w", pady=(6, 0))
        ui.wrap_to(self.status_label, self, 8)

        if not self.embedded:
            ttk.Button(footer, text="キャンセル", command=self._cancel).pack(side="left")
        else:
            ttk.Button(footer, text="変更を戻す", command=self.reset_draft).pack(side="left")
            self.conflict_button = ttk.Button(footer, text="競合の内容", command=self.show_conflict_details, state="disabled")
            self.conflict_button.pack(side="left", padx=6)
        if not self.future:
            ttk.Button(footer, text="許可をすべて取り消す", command=lambda: self.save(True)).pack(side="left", padx=6)
        save_label = "変更を保存" if self.embedded else "設定を確認"
        self.save_button = ttk.Button(footer, text=save_label, command=self.save, style="Primary.TButton")
        self.save_button.pack(side="right")

        scroller = ui.ScrollableFrame(self)
        scroller.pack(side="top", fill="both", expand=True)
        box = scroller.inner

        # Header card
        header = ttk.Frame(box, style="Card.TFrame", padding=(12, 10))
        header.pack(fill="x", pady=(0, 10))
        self.title_var = tk.StringVar(self, value=self.title or f"スプレッドシートID　{self.book}")
        self.subtitle_var = tk.StringVar(self, value=f"スプレッドシートID　{self.book}" if self.title else "")
        title_label = ttk.Label(header, textvariable=self.title_var, style="CardStrong.TLabel", wraplength=540)
        title_label.pack(anchor="w")
        self.subtitle_label = ttk.Label(header, textvariable=self.subtitle_var, style="CardHint.TLabel", wraplength=540)
        if self.title:
            self.subtitle_label.pack(anchor="w", pady=(2, 0))
        notice = ttk.Label(
            header,
            text="設定は全案件に共通です．禁止が1つでもある依頼は実行しません．数式入力・上書き・削除・任意セル・GASは毎回人が確認します．",
            style="CardHint.TLabel", wraplength=540,
        )
        notice.pack(anchor="w", pady=(4, 0))
        for label in (title_label, self.subtitle_label, notice):
            ui.wrap_to(label, header, 28)

        # Disclosure & scopes section
        if self.store is not None:
            if not self.future:
                disc_box = ttk.LabelFrame(box, text="構造・GAS取得の開示設定", padding=(12, 8))
                disc_box.pack(fill="x", pady=(0, 10))

                self.disclosure_choice = tk.StringVar(self, value=_disclosure_label(self.original_disclosure))
                self.auto_disclosure_choice = tk.StringVar(self, value=_disclosure_label(self.original_auto_disclosure))

                row1 = ttk.Frame(disc_box)
                row1.pack(fill="x", pady=2)
                ttk.Label(row1, text="管理上の開示上限（詳細を許可できる最大範囲）").pack(side="left")
                disc_combo = ttk.Combobox(
                    row1, textvariable=self.disclosure_choice, state="readonly", width=12,
                    values=("限定", "詳細"),
                )
                disc_combo.pack(side="right")
                disc_combo.bind("<<ComboboxSelected>>", self._sync_disclosure_ui)

                row2 = ttk.Frame(disc_box)
                row2.pack(fill="x", pady=(6, 2))
                ttk.Label(row2, text="自動取得時の既定レベル（確認なしで取得するとき）").pack(side="left")
                self.auto_disclosure_control = ttk.Combobox(
                    row2, textvariable=self.auto_disclosure_choice, state="readonly", width=12,
                    values=("限定", "詳細"),
                )
                self.auto_disclosure_control.pack(side="right")
                self.auto_disclosure_control.bind("<<ComboboxSelected>>", self._sync_disclosure_ui)

                self.disclosure_hint = ttk.Label(disc_box, style="Hint.TLabel", wraplength=530)
                self.disclosure_hint.pack(anchor="w", pady=(6, 0))
                ui.wrap_to(self.disclosure_hint, disc_box, 28)
                self._sync_disclosure_ui()

            scope_box = ttk.LabelFrame(box, text="見出し自動取得・追記の許可範囲", padding=(12, 8))
            scope_box.pack(fill="x", pady=(0, 10))
            scope_row = ttk.Frame(scope_box)
            scope_row.pack(fill="x")
            self.scope_summary_var = tk.StringVar(self)
            ttk.Label(scope_row, textvariable=self.scope_summary_var).pack(side="left")
            ttk.Button(scope_row, text="見出し・追記の範囲を設定", command=self.edit_scopes).pack(side="right")
            self.scope_detail_var = tk.StringVar(self)
            scope_detail = ttk.Label(scope_box, textvariable=self.scope_detail_var, style="Hint.TLabel",
                                     wraplength=530, justify="left")
            scope_detail.pack(anchor="w", pady=(4, 0))
            ui.wrap_to(scope_detail, scope_box, 28)
            self._refresh_scope_summary()

        # Permissions section (READS then ACTIONS — order preserved for compatibility)
        read_box = ttk.LabelFrame(box, text="読み取り", padding=(12, 8))
        read_box.pack(fill="x", pady=(0, 10))
        write_box = ttk.LabelFrame(box, text="書き込み", padding=(12, 8))
        write_box.pack(fill="x", pady=(0, 10))

        for action, label in LABELS.items():
            parent_box = read_box if action in READS else write_box
            mode, until = self.rules.get(action, ("確認", 0))
            mode = self.policy_snapshot.mode(action) if self.policy_snapshot else (
                "確認" if (until and until <= time.time()) or (action in ALWAYS_REVIEWED and mode == "許可")
                else mode
            )
            choices = states(action)
            if self.store is None and action in {"header", "append"}:
                if mode != "許可":
                    choices = tuple(value for value in choices if value != "許可")
            row = ttk.Frame(parent_box)
            row.pack(fill="x", pady=3)
            ttk.Label(row, text=label).pack(side="left")
            choice = ttk.Combobox(row, width=7, state="readonly", values=choices)
            choice.set(mode)
            choice.pack(side="right")
            choice.bind("<<ComboboxSelected>>",
                        lambda _event, name=action: self.rule_touched.add(name))
            if self.store is None and action in {"header", "append"}:
                choice.configure(state="disabled")
            self.expiry_labels[action] = ttk.Label(row, style="Hint.TLabel")
            self.controls[action] = choice
        self._show_expiries()

        # Duration row
        dur_box = ttk.Frame(box)
        dur_box.pack(fill="x", pady=(2, 6))
        ttk.Label(dur_box, text="許可の有効期限").pack(side="left")
        self.duration = ttk.Combobox(dur_box, state="readonly", width=16, values=["既存の期限を維持", *DURATIONS])
        self.duration.set("既存の期限を維持" if self.rules else "30日")
        self.duration.pack(side="right")
        duration_hint = ttk.Label(
            box, style="Hint.TLabel", wraplength=540,
            text="期限は，この画面で「許可」を選んだ操作に適用します．既存の許可を延長するには，その操作で「許可」を選び直します．"
                 "「既存の期限を維持」では，新たに許可する操作の期限は30日です．")
        duration_hint.pack(anchor="w")
        ui.wrap_to(duration_hint, box, 8)

    def _sync_disclosure_ui(self, _event=None):
        if self.disclosure_choice is None or self.auto_disclosure_control is None:
            return
        limit = _disclosure_code(self.disclosure_choice.get())
        if limit == "limited":
            self.auto_disclosure_choice.set("限定")
            self.auto_disclosure_control.configure(state="disabled")
            self.disclosure_hint.configure(
                text="シート名，数式内の文字列，設定値を伏せます．構造の取得時は，確認画面で今回だけ「詳細」を選べます．"
            )
        else:
            self.auto_disclosure_control.configure(state="readonly")
            auto = _disclosure_code(self.auto_disclosure_choice.get())
            if auto == "full":
                self.disclosure_hint.configure(
                    text="構造の自動取得にもシート名，数式内の文字列，設定値を含めます．通常のセル値は含めません．"
                )
            else:
                self.disclosure_hint.configure(
                    text="自動取得には「限定」を使います．確認画面では「詳細」も選べます．"
                )

    def _refresh_scope_summary(self):
        if self.scope_summary_var is None:
            return
        h_count = len(self.header_values or ())
        a_count = len(self.append_values or ())
        self.scope_summary_var.set(f"見出し範囲 {h_count} 件　／　追記タブ {a_count} 件")
        lines = []
        for gid, row, first, last in sorted(self.header_values or ())[:3]:
            name = self.scope_names.get(gid, f"タブID {gid}")
            lines.append(f"見出し：{name} {access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row}")
        if h_count > 3:
            lines.append(f"  ほか見出し {h_count - 3} 件")
        for gid in sorted(self.append_values or ())[:3]:
            name = self.scope_names.get(gid, f"タブID {gid}")
            lines.append(f"追記：{name}")
        if a_count > 3:
            lines.append(f"  ほか追記 {a_count - 3} 件")
        self.scope_detail_var.set("\n".join(lines) if lines else "未登録（見出し自動取得や追記を許可する場合に登録します）")

    def update_cached_tabs(self, tabs, *, title=None):
        self.cached_tabs = list(tabs)
        self.scope_names.update({t["id"]: t["name"] for t in tabs})
        if title:
            self.title = title
            self.title_var.set(title)
            self.subtitle_var.set(f"スプレッドシートID　{self.book}")
            if not self.subtitle_label.winfo_manager():
                self.subtitle_label.pack(anchor="w", pady=(2, 0))
        self._refresh_scope_summary()

    def edit_scopes(self):
        updated = edit_scopes_dialog(
            self, self.book, self.header_values, self.append_values,
            cached_tabs=self.cached_tabs,
            auto_load=self.auto_load_scopes,
            on_tabs_loaded=self._handle_tabs_loaded,
        )
        if updated is not None:
            self.header_values, self.append_values, names = updated
            self.scope_names.update(names)
            self._refresh_scope_summary()
            self.status_var.set("範囲の下書きを更新しました．保存すると反映されます．")
        toplevel = self.winfo_toplevel()
        if not self.embedded and toplevel.winfo_exists():
            try:
                toplevel.grab_set()
            except tk.TclError:
                pass

    def _handle_tabs_loaded(self, tabs):
        self.cached_tabs = list(tabs)
        self.scope_names.update({t["id"]: t["name"] for t in tabs})
        if self.on_tabs_loaded is not None:
            self.on_tabs_loaded(tabs)

    def _show_expiries(self):
        now = self.policy_snapshot.checked_at if self.policy_snapshot else time.time()
        for action, label in self.expiry_labels.items():
            mode, expires = self.rules.get(action, ("確認", 0))
            if mode != "許可":
                label.configure(text="")
                label.pack_forget()
                continue
            text = date(expires) if expires else "無期限"
            label.configure(text=f"期限切れ（{text}）" if expires and expires <= now else text)
            label.pack(side="right", padx=8)

    def reset_draft(self):
        if self.store is not None:
            self.policy_snapshot = self.store.snapshot_policy(self.book)
            self.rules = {action: (mode, expires) for action, mode, expires in self.policy_snapshot.rules}
            self._show_expiries()
            self.rule_touched.clear()
            self.header_values = set(self.policy_snapshot.header_ranges)
            self.append_values = set(self.policy_snapshot.append_tabs)
            self.original_headers = set(self.header_values)
            self.original_appends = set(self.append_values)
            self.original_disclosure = self.policy_snapshot.ceiling
            self.original_auto_disclosure = self.policy_snapshot.auto
            self.conflict_snapshot = None
            if self.embedded:
                self.conflict_button.configure(state="disabled")
            if self.disclosure_choice is not None:
                self.disclosure_choice.set(_disclosure_label(self.original_disclosure))
                self.auto_disclosure_choice.set(_disclosure_label(self.original_auto_disclosure))
                self._sync_disclosure_ui()
            self._refresh_scope_summary()
        for action, control in self.controls.items():
            mode = self.policy_snapshot.mode(action) if self.policy_snapshot else self.rules.get(action, ("確認", 0))[0]
            control.set(mode)
        self.duration.set("既存の期限を維持" if self.rules else "30日")
        self.status_var.set("変更を元に戻しました．")

    def is_dirty(self):
        for action, control in self.controls.items():
            old = self.rules.get(action, ("確認", 0))[0]
            shown = self.policy_snapshot.mode(action) if self.policy_snapshot else old
            if control.get() != shown or action in self.rule_touched:
                return True
        return bool(self.store is not None and (
            self.header_values != self.original_headers or self.append_values != self.original_appends
            or (self.disclosure_choice is not None and _disclosure_code(self.disclosure_choice.get()) != self.original_disclosure)
            or (self.auto_disclosure_choice is not None and _disclosure_code(self.auto_disclosure_choice.get()) != self.original_auto_disclosure)
        ))

    def show_conflict(self, current, *, expired=False):
        self.conflict_snapshot = current
        if self.embedded:
            self.conflict_button.configure(state="normal")
        if expired:
            self.status_var.set("期限が切れた許可は保存していません．延長する操作で「許可」を選び直し，期限を指定してください．"
                                "下書きは保持しています．")
            return
        self.status_var.set(
            "この画面を開いた後に，別の画面で設定が保存されたため保存していません"
            f"（設定の版 {self.policy_snapshot.book_rev} → {current.book_rev}）．"
            "下書きは保持しています．「競合の内容」で変更点を確認してください．"
        )

    def show_conflict_details(self):
        if self.conflict_snapshot is None:
            return
        base, current = self.policy_snapshot, self.conflict_snapshot
        before = {name: (mode, expiry) for name, mode, expiry in base.rules}
        after = {name: (mode, expiry) for name, mode, expiry in current.rules}
        changes = [name for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)]
        details = "変更された許可項目　" + ("，".join(LABELS.get(name, name) for name in changes) if changes else "なし")
        if base.ceiling != current.ceiling:
            details += f"\n開示上限　{_disclosure_label(base.ceiling)} → {_disclosure_label(current.ceiling)}"
        if base.auto != current.auto:
            details += f"\n自動取得の既定　{_disclosure_label(base.auto)} → {_disclosure_label(current.auto)}"
        if base.header_ranges != current.header_ranges:
            details += "\n見出し範囲　変更あり"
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
            old, until = self.rules.get(action, ("確認", 0))
            mode = control.get()
            observed = self.policy_snapshot.mode(action) if self.policy_snapshot else old
            if not revoke and mode == observed and action not in self.rule_touched:
                continue
            if revoke and old == "許可":
                mode = "確認"
            if revoke and old != "許可":
                continue
            if mode == "許可":
                if self.duration.get() in DURATIONS:
                    until = expiry(self.duration.get())
                elif old != "許可" or (until and until <= time.time()):
                    until = expiry("30日")
            else:
                until = 0
            if (mode, until) != (old, self.rules.get(action, ("確認", 0))[1]):
                proposed[action] = mode, until

        scopes_changed = self.store is not None and not revoke and (
            self.header_values != self.original_headers or self.append_values != self.original_appends
        )
        new_disclosure = _disclosure_code(self.disclosure_choice.get()) if self.disclosure_choice is not None else None
        new_auto = _disclosure_code(self.auto_disclosure_choice.get()) if self.auto_disclosure_choice is not None else None
        if new_disclosure == "limited":
            new_auto = "limited"
        disclosure_changed = (
            self.store is not None and not self.future and not revoke
            and new_disclosure is not None and new_disclosure != self.original_disclosure
        )
        auto_disclosure_changed = (
            self.store is not None and not self.future and not revoke
            and new_auto is not None and new_auto != self.original_auto_disclosure
        )

        if self.store is not None and not revoke and self.controls["header"].get() == "許可" and not self.header_values:
            messagebox.showerror("範囲を指定してください", "見出しの自動取得を許可するには，対象範囲を登録してください．",
                                 parent=self.winfo_toplevel())
            return False
        if self.store is not None and not revoke and self.controls["append"].get() == "許可" and not self.append_values:
            messagebox.showerror("範囲を指定してください", "追記を許可するには，対象タブを登録してください．",
                                 parent=self.winfo_toplevel())
            return False

        has_changes = bool(proposed or scopes_changed or disclosure_changed or auto_disclosure_changed)
        if not has_changes:
            if self.embedded:
                if not revoke and self.duration.get() != ("既存の期限を維持" if self.rules else "30日"):
                    self.status_var.set("期限だけでは保存しません．延長する操作で「許可」を選び直してから保存してください．")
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
            lines = [f"{LABELS[k]}　{v} " + (date(t) if t else "無期限" if v == "許可" else "")
                     for k, (v, t) in proposed.items()]
            if scopes_changed:
                def tab_name(gid):
                    return self.scope_names.get(gid, "タブ名未取得")
                lines.append("見出し範囲")
                lines.extend(
                    f"  {tab_name(gid)}（タブID {gid}） {access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row}"
                    for gid, row, first, last in sorted(self.header_values)
                )
                lines.append("追記タブ")
                lines.extend(f"  {tab_name(gid)}（タブID {gid}）" for gid in sorted(self.append_values))
            if disclosure_changed:
                lines.append(f"開示上限　{_disclosure_label(new_disclosure)}")
            if auto_disclosure_changed:
                lines.append(f"自動取得時の既定レベル　{_disclosure_label(new_auto)}")
            prompt = "今回の適用に成功した後，次の設定を保存しますか？" if self.future else "次の設定を保存しますか？"
            if not messagebox.askyesno("設定の確認", prompt + "\n\n" + "\n".join(lines),
                                       parent=self.winfo_toplevel(), default="no"):
                return False

        payload = {"__changes__": proposed}
        if self.policy_snapshot is not None:
            payload["__policy_snapshot__"] = self.policy_snapshot
            payload["__dirty_fields__"] = tuple(
                name for name, changed in (
                    ("rules", bool(proposed)), ("headers", scopes_changed and self.header_values != self.original_headers),
                    ("append_tabs", scopes_changed and self.append_values != self.original_appends),
                    ("ceiling", disclosure_changed), ("auto", auto_disclosure_changed),
                ) if changed
            )
        if scopes_changed:
            payload["__scopes__"] = (set(self.header_values), set(self.append_values))
        if disclosure_changed:
            payload["__disclosure__"] = new_disclosure
        if auto_disclosure_changed:
            payload["__auto_disclosure__"] = new_auto
        self.result = payload
        if self.on_saved is not None:
            return self.on_saved(payload) is not False
        return True


def permissions(parent, book, rules, *, future=False, store=None, title="", cached_tabs=None,
                auto_load_scopes=True):
    """Modal dialog wrapper around PermissionEditor (compatible with write review & tests)."""
    dialog = tk.Toplevel(parent)
    dialog.title("許可の設定")
    ui.fit_window(dialog, 660, 680, min_width=560, min_height=460)

    box = ttk.Frame(dialog, padding=18)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="このファイルへの依頼の扱い", style="Title.TLabel").pack(anchor="w", pady=(0, 8))

    result = {}

    def saved(payload):
        nonlocal result
        result = payload
        dialog.destroy()

    editor = PermissionEditor(
        box, book, rules, future=future, store=store, title=title,
        cached_tabs=cached_tabs, on_saved=saved, on_cancel=dialog.destroy,
        embedded=False, confirm_before_save=True, auto_load_scopes=auto_load_scopes,
    )
    editor.pack(fill="both", expand=True)
    dialog.bind("<Escape>", lambda _e: dialog.destroy())
    dialog.transient(parent.winfo_toplevel())
    dialog.grab_set()
    parent.wait_window(dialog)
    if store is None:
        return result.get("__changes__", {})
    return result
