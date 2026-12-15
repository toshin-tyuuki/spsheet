"""Interactive permission choices attached to a reviewed write."""
import tkinter as tk
from tkinter import ttk

from spsheet_core.access import ACTIONS
from spsheet_core.permissions import permissions as edit_permissions


def permission_options(frame, plan, reviewed, store):
    panel = ttk.LabelFrame(frame, text="今後の許可（このファイルへの同種の変更）", padding=(12, 8))
    panel.pack(fill="x", pady=(0, 10))
    book = plan.spreadsheet_id
    rules = store.rules(book)
    actions, manual = store.required(plan)
    pending = {}
    option = tk.StringVar(panel, value="once")
    ttk.Radiobutton(panel, variable=option, value="once",
                    text="今回のみ（現在の許可設定を変更しない）").pack(anchor="w")
    if len(actions) == 1 and not manual and actions <= {"create", "managed"} and not (
            reviewed.batch is not None and (reviewed.batch.rich or reviewed.batch.overwrites or reviewed.batch.formulas)):
        action = next(iter(actions))
        ttk.Radiobutton(panel, variable=option, value="always",
                        text=f"このファイル全体で「{ACTIONS[action]}」を常に許可する（無期限）").pack(anchor="w", pady=(3, 0))

    custom_row = ttk.Frame(panel)
    custom_row.pack(fill="x", pady=(3, 0))

    def edit():
        nonlocal pending
        pending = edit_permissions(panel, book, rules, future=True, store=store,
                                   title=reviewed.title if reviewed else "")
        option.set("custom" if pending else "once")
        custom.configure(text=f"詳細設定を保存（{len(pending)} 項目）" if pending else "詳細を設定する")

    custom = ttk.Radiobutton(custom_row, variable=option, value="custom", text="詳細を設定する", command=edit)
    custom.pack(side="left")
    edit_btn = ttk.Button(custom_row, text="設定を開く…", style="Plain.TButton", command=edit)
    edit_btn.pack(side="left", padx=(8, 0))

    def _disable(widget):
        for child in widget.winfo_children():
            try:
                child.configure(state="disabled")
            except tk.TclError:
                pass
            _disable(child)

    def collect():
        choice = option.get()
        _disable(panel)
        if choice == "always":
            return {action: ("許可", 0)}
        return pending if choice == "custom" else {}
    return collect
