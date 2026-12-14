"""Interactive permission choices attached to a reviewed write."""
import tkinter as tk
from tkinter import ttk

from spsheet_core.access import ACTIONS
from spsheet_core.permissions import permissions as edit_permissions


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
    if len(actions) == 1 and not manual and actions <= {"create", "managed"} and not (
            reviewed.batch is not None and (reviewed.batch.rich or reviewed.batch.overwrites or reviewed.batch.formulas)):
        action = next(iter(actions))
        ttk.Radiobutton(panel, variable=option, value="always",
                        text=f"このファイル全体で「{ACTIONS[action]}」を常に許可する（無期限）").pack(anchor="w")

    def edit():
        nonlocal pending
        pending = edit_permissions(panel, book, rules, future=True)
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
