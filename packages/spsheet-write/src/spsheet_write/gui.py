"""Interactive permission choices attached to a reviewed write."""

import tkinter as tk
from tkinter import ttk

from spsheet_core import review_style as ui
from spsheet_core.access import ACTIONS
from spsheet_core.permissions import permissions as edit_permissions


def permission_options(frame, plan, reviewed, store, *, on_choice=None):
    panel = ttk.LabelFrame(frame, text="今後の許可（このスプレッドシートへの同種の変更）", padding=(12, 8))
    panel.pack(fill="x", pady=(0, 10))
    book = plan.spreadsheet_id
    actions, manual = store.required(plan)
    pending = {}
    option = tk.StringVar(panel, value="once")
    ttk.Radiobutton(panel, variable=option, value="once", text="今回のみ（現在の許可設定を変更しない）").pack(
        anchor="w"
    )
    if (
        len(actions) == 1
        and not manual
        and actions <= {"create", "managed"}
        and not (
            reviewed.batch is not None and (reviewed.batch.rich or reviewed.batch.overwrites or reviewed.batch.formulas)
        )
    ):
        action = next(iter(actions))
        ttk.Radiobutton(
            panel,
            variable=option,
            value="always",
            text=f"このスプレッドシート全体で「{ACTIONS[action]}」を常に許可する（無期限）",
        ).pack(anchor="w", pady=(3, 0))

    def edit():
        nonlocal pending
        pending = edit_permissions(panel, book, {}, future=True, store=store, title=reviewed.title if reviewed else "")
        option.set("custom" if pending else "once")
        custom.configure(text="設定した詳細を適用の成功後に保存する" if pending else "詳細を設定する…")

    custom = ttk.Radiobutton(panel, variable=option, value="custom", text="詳細を設定する…", command=edit)
    custom.pack(anchor="w", pady=(3, 0))
    ui.tooltip(custom, "選択すると詳細な許可設定を開きます．キャンセルすると「今回のみ」に戻ります．")

    if on_choice:

        def changed(*_):
            mode = option.get()
            detail = (
                sum(len(value) if isinstance(value, dict) else 1 for key, value in pending.items() if key != "base")
                if pending
                else 0
            )
            on_choice(
                f"{ACTIONS[action]}を無期限で許可"
                if mode == "always"
                else f"詳細設定 {detail} 件"
                if mode == "custom" and pending
                else ""
            )

        option.trace_add("write", changed)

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
            return {"rules": {action: ("許可", 0)}}
        return pending if choice == "custom" else {}

    return collect
