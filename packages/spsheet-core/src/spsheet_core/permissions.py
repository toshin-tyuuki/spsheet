"""Human controlled access settings shared by management and write review UIs."""
import time
import threading
import queue
import tkinter as tk
from tkinter import messagebox, ttk

from . import access
from . import access_scopes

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


def permissions(parent, book, rules, *, future=False, store=None):
    dialog = tk.Toplevel(parent)
    dialog.title("許可の設定")
    box = ttk.Frame(dialog, padding=20)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="このファイルへの依頼の扱い", style="Title.TLabel").pack(anchor="w")
    ttk.Label(box, text=book, wraplength=550).pack(anchor="w", pady=(4, 14))
    ttk.Label(box, text="このファイルの設定は全案件に適用されます．禁止した操作が一つでもあると，依頼全体を見送ります．",
              wraplength=540).pack(anchor="w")
    ttk.Label(box, text="許可した操作は確認なしで実行します．数式の入力や部分書式が失われる変更は毎回確認します．"
              "見出しの許可は登録した座標に適用され，行の挿入などで値が変わっても有効です．"
              "任意のセルの依頼では，毎回人が選びます．", style="Hint.TLabel", wraplength=540).pack(anchor="w")
    header_values = None
    append_values = None
    disclosure_choice = None
    scope_names = {}
    if store is not None:
        original_headers = header_values = store.headers(book)
        original_appends = append_values = store.append_ids(book)
        original_disclosure = store.disclosure(book)
        disclosure_choice = tk.StringVar(
            dialog, value="限定" if original_disclosure == "limited" else "詳細")

        def edit_scopes():
            scope_headers = set(header_values)
            scope_appends = set(append_values)
            scope = tk.Toplevel(dialog)
            scope.title("範囲ごとの許可")
            scope.transient(dialog)
            scope.geometry("700x560")
            scope.minsize(660, 520)
            frame = ttk.Frame(scope, padding=16)
            frame.pack(fill="both", expand=True)
            ttk.Label(frame, text="自動取得・追記を許可する範囲", style="Strong.TLabel").pack(anchor="w")
            ttk.Label(frame, text="タブ一覧は「タブ名を取得」を押したときだけGoogleから読み込みます．"
                      "許可はタブIDで保存するため，タブ名の変更後も対象を特定できます．",
                      style="Hint.TLabel", wraplength=590).pack(anchor="w", pady=(3, 8))

            tabs: dict[int, dict] = {}
            rows: dict[str, tuple] = {}
            fetched_tabs = queue.Queue()
            tree = ttk.Treeview(frame, columns=("type", "target"), show="headings", height=8)
            tree.heading("type", text="操作")
            tree.heading("target", text="タブと範囲")
            tree.column("type", width=145, stretch=False)
            tree.column("target", width=370)
            tree.pack(fill="both", expand=True)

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

            def load_tabs():
                load_button.configure(state="disabled")
                load_status.set("Googleからタブ一覧を読み込んでいます…")

                def fetch():
                    try:
                        fetched_tabs.put((access_scopes.fetch_tabs(book), None))
                    except Exception as exc:
                        fetched_tabs.put((None, exc))

                threading.Thread(target=fetch, daemon=True).start()
                scope.after(100, finish_tab_fetch)

            def finish_tab_fetch():
                if not scope.winfo_exists():
                    return
                try:
                    loaded, error = fetched_tabs.get_nowait()
                except queue.Empty:
                    scope.after(100, finish_tab_fetch)
                    return
                load_button.configure(state="normal")
                if error:
                    load_status.set("タブ一覧を取得できません．接続と共有権限を確認してください．")
                    return
                if not loaded:
                    load_status.set("タブ情報がありません．")
                    return
                tabs.clear()
                tabs.update({tab["id"]: tab for tab in loaded})
                scope_names.update({tab["id"]: tab["name"] for tab in loaded})
                tab_choice.configure(values=[f"{tab['name']}（タブID {tab['id']}）" for tab in loaded])
                tab_choice.set(f"{loaded[0]['name']}（タブID {loaded[0]['id']}）")
                load_status.set(f"{len(loaded)} 個のタブを取得しました．")
                refresh_scopes()

            load_row = ttk.Frame(frame)
            load_row.pack(fill="x", pady=(8, 0))
            load_button = ttk.Button(load_row, text="タブ名を取得", command=load_tabs)
            load_button.pack(side="left")
            load_status = tk.StringVar(scope, value="タブ名の取得時にGoogleへ読み取り専用で接続します．")
            ttk.Label(load_row, textvariable=load_status, style="Hint.TLabel").pack(side="left", padx=8)

            choices = ttk.Frame(frame)
            choices.pack(fill="x", pady=(10, 0))
            ttk.Label(choices, text="対象タブ").grid(row=0, column=0, sticky="w")
            tab_choice = ttk.Combobox(choices, state="readonly", width=42)
            tab_choice.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(8, 0))
            ttk.Label(choices, text="見出し範囲（A1形式）").grid(row=1, column=0, sticky="w", pady=(7, 0))
            range_entry = ttk.Entry(choices)
            range_entry.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=(7, 0))
            ttk.Label(choices, text="例　B1:D1").grid(row=2, column=0, sticky="w", pady=(7, 0))

            def selected_gid():
                selected = tab_choice.get()
                for gid, tab in tabs.items():
                    if selected == f"{tab['name']}（タブID {gid}）":
                        return gid, tab
                raise ValueError("先に「タブ名を取得」を押して対象タブを選んでください．")

            def add_header():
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

            ttk.Button(choices, text="見出し範囲を追加", command=add_header).grid(row=1, column=2, pady=(7, 0))
            ttk.Button(choices, text="このタブへの追記を許可", command=add_append).grid(row=2, column=1, sticky="w", padx=(8, 0), pady=(7, 0))
            ttk.Button(choices, text="選択した許可を削除",
                       command=lambda: remove_scopes(tree.selection())).grid(
                           row=2, column=2, pady=(7, 0))
            choices.columnconfigure(1, weight=1)

            def remove_scope(item):
                kind, value = rows[item]
                (scope_headers if kind == "header" else scope_appends).discard(value)

            def remove_scopes(items):
                for item in items:
                    if item in rows:
                        remove_scope(item)
                refresh_scopes()

            refresh_scopes()

            def save_scopes():
                nonlocal header_values, append_values
                header_values, append_values = scope_headers, scope_appends
                scope.destroy()

            ttk.Button(frame, text="保存", command=save_scopes).pack(anchor="e", pady=(10, 0))
            scope.grab_set()
            dialog.wait_window(scope)
            if dialog.winfo_exists():
                dialog.grab_set()

        ttk.Button(box, text="見出し・追記の範囲を設定", command=edit_scopes).pack(anchor="w", pady=(8, 0))
        if not future:
            disclosure_row = ttk.Frame(box)
            disclosure_row.pack(fill="x", pady=(8, 0))
            ttk.Label(disclosure_row, text="構造取得でAIに渡す文字列").pack(side="left")
            disclosure_control = ttk.Combobox(
                disclosure_row, textvariable=disclosure_choice, state="readonly", width=16,
                values=("限定", "詳細"),
            )
            disclosure_control.pack(side="right")
            ttk.Label(
                box,
                text="「限定」ではタブ名・数式内の文字列・条件値を伏せます．"
                     "「詳細」ではこれらの文字列もAIに渡します．通常のセル値はどちらも取得しません．",
                style="Hint.TLabel", wraplength=540,
            ).pack(anchor="w", pady=(2, 0))
    controls = {}
    for action, label in LABELS.items():
        mode, until = rules.get(action, ("確認", 0))
        if (until and until <= time.time()) or (action in ALWAYS_REVIEWED and mode == "許可"):
            mode = "確認"
        choices = states(action)
        if store is None and action in {"header", "append"}:
            if mode != "許可":
                choices = tuple(value for value in choices if value != "許可")
        if action == next(iter(ACTIONS)):
            ttk.Label(box, text="書き込み", style="Strong.TLabel").pack(anchor="w", pady=(10, 0))
        elif action == next(iter(READS)):
            ttk.Label(box, text="読み取り", style="Strong.TLabel").pack(anchor="w", pady=(10, 0))
        row = ttk.Frame(box)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text=label).pack(side="left")
        choice = ttk.Combobox(row, width=6, state="readonly", values=choices)
        choice.set(mode)
        choice.pack(side="right")
        if store is None and action in {"header", "append"}:
            choice.configure(state="disabled")
        if mode == "許可":
            ttk.Label(row, text=date(until) if until else "無期限", style="Hint.TLabel").pack(side="right", padx=8)
        controls[action] = choice
    row = ttk.Frame(box)
    row.pack(fill="x", pady=10)
    ttk.Label(row, text="許可の有効期限").pack(side="left")
    duration = ttk.Combobox(row, state="readonly", width=14, values=["既存の期限を維持", *DURATIONS])
    duration.set("既存の期限を維持" if rules else "30日")
    duration.pack(side="right")
    ttk.Label(box, text="「既存の期限を維持」では，新たに許可する操作の期限は30日です．", style="Hint.TLabel").pack(anchor="w")
    result = {}

    def save(revoke=False):
        proposed = {}
        for action, control in controls.items():
            if store is None and action in {"header", "append"}:
                continue
            old, until = rules.get(action, ("確認", 0))
            mode = control.get()
            if revoke and old == "許可":
                mode = "確認"
            if revoke and old != "許可":
                continue
            if mode == "許可":
                if duration.get() in DURATIONS:
                    until = expiry(duration.get())
                elif old != "許可" or (until and until <= time.time()):
                    until = expiry("30日")
            else:
                until = 0
            if (mode, until) != (old, rules.get(action, ("確認", 0))[1]):
                proposed[action] = mode, until
        scopes_changed = store is not None and not revoke and (
            header_values != original_headers or append_values != original_appends)
        disclosure_changed = (
            store is not None and not future and not revoke
            and ("full" if disclosure_choice.get() == "詳細" else "limited") != original_disclosure
        )
        if store is not None and not revoke and controls["header"].get() == "許可" and not header_values:
            messagebox.showerror("範囲を指定してください", "見出しの自動取得を許可するには，対象範囲を登録してください．",
                                 parent=dialog)
            return
        if store is not None and not revoke and controls["append"].get() == "許可" and not append_values:
            messagebox.showerror("範囲を指定してください", "追記を許可するには，対象タブを登録してください．", parent=dialog)
            return
        if proposed or scopes_changed or disclosure_changed:
            lines = [f"{LABELS[k]}　{v} " + (date(t) if t else "無期限" if v == "許可" else "")
                     for k, (v, t) in proposed.items()]
            if scopes_changed:
                def tab_name(gid):
                    return scope_names.get(gid, "タブ名未取得")
                lines.append("見出し範囲")
                lines.extend(
                    f"  {tab_name(gid)}（タブID {gid}） {access_scopes.column_label(first)}{row}:{access_scopes.column_label(last)}{row}"
                    for gid, row, first, last in sorted(header_values)
                )
                lines.append("追記タブ")
                lines.extend(f"  {tab_name(gid)}（タブID {gid}）" for gid in sorted(append_values))
            if disclosure_changed:
                lines.append(f"構造取得でAIに渡す文字列　{disclosure_choice.get()}")
            prompt = "今回の適用に成功した後，次の設定を保存しますか？" if future else "次の設定を保存しますか？"
            if not messagebox.askyesno("設定の確認", prompt + "\n\n" + "\n".join(lines),
                                       parent=dialog, default="no"):
                return
        if scopes_changed:
            result["__scopes__"] = header_values, append_values
        if disclosure_changed:
            result["__disclosure__"] = (
                "full" if disclosure_choice.get() == "詳細" else "limited"
            )
        result["__changes__"] = proposed
        dialog.destroy()

    buttons = ttk.Frame(box)
    buttons.pack(fill="x", pady=(16, 0))
    ttk.Button(buttons, text="キャンセル", command=dialog.destroy).pack(side="left")
    if not future:
        ttk.Button(buttons, text="許可をすべて取り消す", command=lambda: save(True)).pack(side="left", padx=6)
    ttk.Button(buttons, text="設定を確認", command=save, style="Primary.TButton").pack(side="right")
    dialog.transient(parent.winfo_toplevel())
    dialog.grab_set()
    parent.wait_window(dialog)
    if store is None:
        return result.get("__changes__", {})
    return result
