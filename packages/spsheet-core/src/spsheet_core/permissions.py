"""Human controlled access settings shared by management and write review UIs."""
import time
import tkinter as tk
from tkinter import messagebox, ttk

from . import access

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
    if store is not None:
        original_headers = header_values = store.headers(book)
        original_appends = append_values = store.append_ids(book)

        def edit_scopes():
            scope = tk.Toplevel(dialog)
            scope.title("範囲ごとの許可")
            scope.transient(dialog)
            frame = ttk.Frame(scope, padding=16)
            frame.pack(fill="both", expand=True)
            ttk.Label(frame, text="見出しとして自動取得する範囲", style="Strong.TLabel").pack(anchor="w")
            ttk.Label(frame, text="タブID,行,開始列,終了列を1行に1範囲で入力．空欄は自動許可しません．",
                      style="Hint.TLabel", wraplength=520).pack(anchor="w", pady=(3, 6))
            headers = tk.Text(frame, height=6, width=64)
            headers.pack(fill="both", expand=True)
            headers.insert("1.0", "\n".join(",".join(map(str, r)) for r in sorted(header_values)))
            ttk.Label(frame, text="追記を許可するタブID（カンマ区切り）", style="Strong.TLabel").pack(anchor="w", pady=(10, 3))
            appends = ttk.Entry(frame)
            appends.pack(fill="x")
            appends.insert(0, ",".join(map(str, sorted(append_values))))

            def save_scopes():
                nonlocal header_values, append_values
                try:
                    parsed_headers = set()
                    for line in headers.get("1.0", "end").splitlines():
                        if line.strip():
                            values = tuple(int(part.strip()) for part in line.split(","))
                            if (len(values) != 4 or values[0] < 0 or values[1] < 1
                                    or values[2] < 1 or values[3] < values[2]):
                                raise ValueError
                            parsed_headers.add(values)
                    parsed_appends = {int(part.strip()) for part in appends.get().split(",") if part.strip()}
                    if any(value < 0 for value in parsed_appends):
                        raise ValueError
                except ValueError:
                    messagebox.showerror("入力を確認してください", "タブID・行・列は指定形式の整数で入力してください．", parent=scope)
                    return
                header_values, append_values = parsed_headers, parsed_appends
                scope.destroy()

            ttk.Button(frame, text="保存", command=save_scopes).pack(anchor="e", pady=(10, 0))
            scope.grab_set()
            dialog.wait_window(scope)
            if dialog.winfo_exists():
                dialog.grab_set()

        ttk.Button(box, text="見出し・追記の範囲を設定", command=edit_scopes).pack(anchor="w", pady=(8, 0))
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
        if store is not None and not revoke and controls["header"].get() == "許可" and not header_values:
            messagebox.showerror("範囲を指定してください", "見出しの自動取得を許可するには，対象範囲を登録してください．",
                                 parent=dialog)
            return
        if store is not None and not revoke and controls["append"].get() == "許可" and not append_values:
            messagebox.showerror("範囲を指定してください", "追記を許可するには，対象タブを登録してください．", parent=dialog)
            return
        if proposed or scopes_changed:
            lines = [f"{LABELS[k]}　{v} " + (date(t) if t else "無期限" if v == "許可" else "")
                     for k, (v, t) in proposed.items()]
            if scopes_changed:
                lines.append(f"見出し範囲　{len(header_values)} 件")
                lines.append(f"追記タブ　{len(append_values)} 件")
            prompt = "今回の適用に成功した後，次の設定を保存しますか？" if future else "次の設定を保存しますか？"
            if not messagebox.askyesno("設定の確認", prompt + "\n\n" + "\n".join(lines),
                                       parent=dialog, default="no"):
                return
        if scopes_changed:
            result["__scopes__"] = header_values, append_values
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
