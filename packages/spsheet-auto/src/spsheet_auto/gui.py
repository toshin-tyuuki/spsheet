"""Human controls, shown only on the trusted runner's desktop."""
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from spsheet_core import default_inbox, review_style as ui
from .engine import ACTIONS, STATES

DURATIONS = {"1日": 1, "7日": 7, "30日": 30, "無期限": 0}


def expiry(duration):
    days = DURATIONS[duration]
    return int(time.time()) + days * 86400 if days else 0


def date(seconds):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(seconds))


def permissions(parent, book, rules, *, future=False):
    dialog = tk.Toplevel(parent)
    dialog.title("自動実行の設定")
    box = ttk.Frame(dialog, padding=20)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="このファイルの自動実行", style="Title.TLabel").pack(anchor="w")
    ttk.Label(box, text=book, wraplength=550).pack(anchor="w", pady=(4, 14))
    ttk.Label(box, text="設定はファイル全体に適用されます．禁止した操作を含む提案はすべて見送ります．",
              wraplength=540).pack(anchor="w")
    ttk.Label(box, text="許可した操作は自動で実行します．数式の入力や部分書式が失われる場合などは毎回確認します．", style="Hint.TLabel").pack(anchor="w")
    controls = {}
    for action, label in ACTIONS.items():
        mode, until = rules.get(action, ("確認", 0))
        if until and until <= time.time():
            mode = "確認"
        row = ttk.Frame(box)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text=label).pack(side="left")
        choice = ttk.Combobox(row, width=6, state="readonly", values=STATES)
        choice.set(mode)
        choice.pack(side="right")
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
        if proposed:
            lines = [f"{ACTIONS[k]}　{v} " + (date(t) if t else "無期限" if v == "許可" else "")
                     for k, (v, t) in proposed.items()]
            prompt = "今回の適用に成功した後，次の設定を保存しますか？" if future else "次の設定を保存しますか？"
            if not messagebox.askyesno("設定の確認", prompt + "\n\n" + "\n".join(lines),
                                       parent=dialog, default="no"):
                return
        result.update(proposed)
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
    return result


def permission_options(frame, plan, reviewed, store):
    panel = ttk.Frame(frame)
    panel.pack(fill="x", pady=(0, 12))
    book = plan.spreadsheet_id
    rules = store.rules(book)
    actions, manual = store.required(plan)
    pending = {}
    option = tk.StringVar(panel, value="once")
    ttk.Label(panel, text="今後の許可", style="Strong.TLabel").pack(anchor="w")
    ttk.Radiobutton(panel, variable=option, value="once", text="今回のみ（設定を変更しない）").pack(anchor="w")
    if len(actions) == 1 and not manual and actions != {"delete"} and not (
            len(reviewed) == 4 and reviewed[3].rich):
        action = next(iter(actions))
        ttk.Radiobutton(panel, variable=option, value="always",
                        text=f"このファイル全体で「{ACTIONS[action]}」を常に許可する（無期限）").pack(anchor="w")

    def edit():
        nonlocal pending
        pending = permissions(panel, book, rules, future=True)
        option.set("custom" if pending else "once")
        custom.configure(text=f"詳細設定を保存（{len(pending)} 項目）" if pending else "詳細を設定する")

    custom = ttk.Radiobutton(panel, variable=option, value="custom", text="詳細を設定する", command=edit)
    custom.pack(anchor="w")

    def collect():
        choice = option.get()
        for child in panel.winfo_children():
            child.configure(state="disabled")
        if choice == "always":
            return {action: ("許可", 0)}
        return pending if choice == "custom" else {}
    return collect


def setup_dialog():
    root = tk.Tk()
    root.title("spsheet  |  初回設定")
    ui.configure(root)
    box = ttk.Frame(root, padding=24)
    box.pack(fill="both", expand=True)
    ttk.Label(box, text="自動実行の準備", style="Title.TLabel").pack(anchor="w")
    ttk.Label(box, text="書き込み用の鍵を選んでください．既定の受信フォルダは保存時に自動で作成します．",
              wraplength=460).pack(anchor="w", pady=12)
    inbox, key = tk.StringVar(root, value=str(default_inbox())), tk.StringVar(root)

    def pick(var, folder):
        path = (filedialog.askdirectory(parent=root, mustexist=True, title="提案専用の受信フォルダ") if folder
                else filedialog.askopenfilename(parent=root, title="書き込み用の鍵を選択", filetypes=[("JSON", "*.json")]))
        if path:
            var.set(path)
        start.configure(state="normal" if inbox.get() and key.get() else "disabled")

    for label, var, folder in [("受信フォルダを選ぶ", inbox, True), ("専用の鍵を選ぶ", key, False)]:
        ttk.Button(box, text=label, command=lambda v=var, f=folder: pick(v, f)).pack(anchor="w")
        ttk.Label(box, textvariable=var, wraplength=460, style="Hint.TLabel").pack(anchor="w", pady=(3, 10))
    result = []

    def save():
        if messagebox.askokcancel("設定の確認", "許可した操作は確認なしで実行されます．\n"
                                  "AIに echo spsheet-harness-probe を実行させ，フックが拒否することを確認しましたか？", parent=root, default="cancel"):
            result.extend([inbox.get(), key.get()])
            root.destroy()
    start = ttk.Button(box, text="保存して開始", style="Primary.TButton", state="disabled", command=save)
    start.pack(anchor="e")
    root.mainloop()
    return result
