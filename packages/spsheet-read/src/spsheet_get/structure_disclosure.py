"""Tk confirmation screen for choosing a structure read's disclosure level."""
from __future__ import annotations


def _choose_structure_disclosure(project, spreadsheet_id, maximum, *, auto_level=None, title="",
                                 reviewed_cells=None, allow_manage=False, auto_fetch_title=True, detail_reason=None):
    """Confirm a structure read, separating this-run level, stored limit and auto-read default."""
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import access_scopes, permissions as perm, review_style as ui

    auto_level = auto_level or "limited"
    from spsheet_core.task_shell import TaskReviewShell
    shell = TaskReviewShell()
    root = shell.root
    root.title("数式・設定の取得  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 720, 660, min_width=540, min_height=460)

    from spsheet_core import review_frame

    outer = ttk.Frame(root, padding=20)
    outer.pack(fill="both", expand=True)
    layout = review_frame.build(outer, "AIに渡す数式・設定を確認",
                                [(f"案件　{project}", "CardStrong.TLabel")], scroll=True)
    footer, frame, card, options = layout.footer, layout.body, layout.card, layout.options
    title_var = tk.StringVar(
        root,
        value=f"ファイル名　{title}" if title else (
            "ファイル名　読み込み中…" if auto_fetch_title else "ファイル名　（未取得）"
        ),
    )
    ttk.Label(card, textvariable=title_var, style="Card.TLabel", wraplength=540).pack(anchor="w", pady=(3, 0))
    ttk.Label(card, text=f"対象ID　{spreadsheet_id}", style="CardHint.TLabel", wraplength=540).pack(anchor="w", pady=(2, 0))
    if reviewed_cells:
        ttk.Label(card, text=f"結合する共有済みセル　{reviewed_cells.name}", style="CardHint.TLabel",
                  wraplength=540).pack(anchor="w", pady=(2, 0))
    limit_label = perm._disclosure_label(maximum)
    auto_label = perm._disclosure_label(auto_level)
    ttk.Label(
        card,
        text=f"現在の管理設定　渡せる範囲の上限：{limit_label}　／　確認なしで取得するときに渡す範囲：{auto_label}",
        style="CardHint.TLabel", wraplength=540,
    ).pack(anchor="w", pady=(4, 0))
    if detail_reason:
        ttk.Label(card, text=f"AIが今回だけシート名や文字も渡すことを求める理由（AIの記述）　{detail_reason}",
                  wraplength=540).pack(anchor="w", pady=(4, 0))
    for label in card.winfo_children():
        ui.wrap_to(label, card, 28)

    # Disclosure level for THIS run (always allows choosing either limited or full)
    level_box = ttk.LabelFrame(frame, text="今回の取得でAIに渡す範囲", padding=(12, 8))
    level_box.pack(fill="x", pady=(0, 10))
    choice = tk.StringVar(root, value="limited")
    ttk.Radiobutton(
        level_box,
        text="シート名や文字を伏せる（今回のみ）　シート名，数式内の文字列，設定値が対象",
        variable=choice, value="limited",
    ).pack(anchor="w")
    ttk.Radiobutton(
        level_box,
        text="シート名や文字も渡す（今回のみ）　シート名，数式内の文字列，設定値も含める",
        variable=choice, value="full",
    ).pack(anchor="w", pady=(5, 0))

    banner = ttk.Frame(level_box, style="Card.TFrame", padding=(10, 6))
    banner.pack(fill="x", pady=(8, 0))
    banner_text = tk.StringVar(root)
    banner_label = ttk.Label(banner, textvariable=banner_text, style="CardHint.TLabel", wraplength=520)
    banner_label.pack(anchor="w")
    ui.wrap_to(banner_label, banner, 24)

    # Separate management-level policy controls (optional)
    update_limit_var = tk.BooleanVar(root, value=False)
    auto_grant_var = tk.StringVar(root, value="once")
    grant_duration_var = tk.StringVar(root, value="30日")
    auto_default_var = tk.StringVar(root, value=perm._disclosure_label(auto_level))
    limit_check = None
    auto_default_combo = None
    grant_dur_combo = None

    toggle_row = ttk.Frame(options)
    toggle_row.pack(fill="x")
    if allow_manage:
        def toggle_policy():
            if policy_box.winfo_manager():
                policy_box.pack_forget()
            else:
                policy_box.pack(fill="x", pady=(6, 4), after=toggle_row)
            sync_ui()

        toggle = ttk.Button(toggle_row, command=toggle_policy)
        toggle.pack(side="left")
        policy_box = ttk.LabelFrame(options, text="このファイルの今後の設定", padding=(12, 8))

        limit_check = ttk.Checkbutton(policy_box, variable=update_limit_var)
        limit_check.pack(anchor="w")

        ttk.Separator(policy_box, orient="horizontal").pack(fill="x", pady=8)
        ttk.Radiobutton(
            policy_box, variable=auto_grant_var, value="once",
            text="次回も毎回確認する（現在の設定を維持）",
        ).pack(anchor="w")
        grant_row = ttk.Frame(policy_box)
        grant_row.pack(fill="x", pady=(4, 0))
        ttk.Radiobutton(
            grant_row, variable=auto_grant_var, value="allow",
            text="今後の構造取得を確認せずに許可する",
        ).pack(side="left")
        ttk.Label(grant_row, text="期限", style="Hint.TLabel").pack(side="left", padx=(10, 4))
        grant_dur_combo = ttk.Combobox(
            grant_row, textvariable=grant_duration_var, state="readonly", width=8,
            values=tuple(perm.DURATIONS),
        )
        grant_dur_combo.pack(side="left")
        ttk.Label(grant_row, text="確認なしで渡す範囲", style="Hint.TLabel").pack(side="left", padx=(10, 4))
        auto_default_combo = ttk.Combobox(
            grant_row, textvariable=auto_default_var, state="readonly", width=18,
            values=(perm.DISCLOSURE_LIMITED, perm.DISCLOSURE_FULL),
        )
        auto_default_combo.pack(side="left")

    from spsheet_core.feedback import Feedback
    feedback = Feedback(options, toggle_parent=toggle_row)

    def sync_ui(*_args):
        selected = choice.get()
        if selected == "full":
            banner.configure(style="Warn.TFrame")
            banner_label.configure(style="Warn.TLabel")
            banner_text.set("人名やURLが式や設定に含まれていないか確認してください．")
        else:
            banner.configure(style="CardRow.TFrame")
            banner_label.configure(style="CardHint.TLabel")
            banner_text.set("式に直接書かれた数値とタブIDは残ります．")
        banner_text.set(banner_text.get() + (" 共有済みの値とシート名も含みます．" if reviewed_cells
                                            else " 通常のセル値は含みません．"))
        if limit_check is not None:
            if selected == "full" and maximum != "full":
                limit_check.configure(
                    text="次回以降の選択肢として，このファイルの渡せる範囲の上限も「シート名や文字も渡す」に更新する",
                    state="normal",
                )
            elif selected == "limited" and maximum == "full":
                limit_check.configure(
                    text="このファイルの渡せる範囲の上限を「シート名や文字を伏せる」に引き下げる（外したままなら上限「シート名や文字も渡す」を維持）",
                    state="normal",
                )
            else:
                if update_limit_var.get():
                    update_limit_var.set(False)
                limit_check.configure(
                    text=f"管理上の渡せる範囲の上限は現在「{limit_label}」のまま維持します",
                    state="disabled",
                )
        if grant_dur_combo is not None and auto_default_combo is not None:
            allowing = auto_grant_var.get() == "allow"
            summary = []
            if update_limit_var.get():
                summary.append("上限を" + perm._disclosure_label(selected) + "に変更")
            if allowing:
                summary.append(f"確認なしで取得 {auto_default_var.get()}・{grant_duration_var.get()}")
            toggle.configure(text=("− " if policy_box.winfo_manager() else "＋ ") +
                             "次回以降の設定" + ("　" + " / ".join(summary) if summary else ""))
            grant_dur_combo.configure(state="readonly" if allowing else "disabled")
            future_limit = selected if update_limit_var.get() else maximum
            if not allowing:
                auto_default_combo.configure(state="disabled")
            elif future_limit != "full":
                if auto_default_var.get() != perm.DISCLOSURE_LIMITED:
                    auto_default_var.set(perm.DISCLOSURE_LIMITED)
                auto_default_combo.configure(state="disabled")
            else:
                auto_default_combo.configure(state="readonly")

    def on_choice_change(*_args):
        if limit_check is not None:
            # A one-time disclosure exception must not silently become a saved limit.
            update_limit_var.set(False)
        sync_ui()

    choice.trace_add("write", on_choice_change)
    update_limit_var.trace_add("write", sync_ui)
    auto_grant_var.trace_add("write", sync_ui)
    grant_duration_var.trace_add("write", sync_ui)
    auto_default_var.trace_add("write", sync_ui)
    sync_ui()

    fetched_title = title
    if not title and auto_fetch_title:
        from spsheet_core.review_style import ThreadWorker

        def show_title(result, error):
            nonlocal fetched_title
            if error is None and result[0]:
                fetched_title = result[0]
                title_var.set(f"ファイル名　{fetched_title}")
            else:
                title_var.set("ファイル名　（取得できませんでした）")

        ThreadWorker(root).submit(lambda: access_scopes.fetch_book_info(spreadsheet_id), show_title)

    result = None

    def finish(accepted=None):
        nonlocal result
        if not (feedback.discard() if accepted is None else feedback.commit()):
            return
        if accepted == "reject":
            result = {"rejected": True}
        elif accepted:
            selected = choice.get()
            grant = None
            auto_pref = None
            update_limit = None
            if allow_manage:
                if update_limit_var.get() and selected != maximum:
                    update_limit = selected
                if auto_grant_var.get() == "allow":
                    grant = ("許可", perm.expiry(grant_duration_var.get()))
                    effective_limit = update_limit or maximum
                    auto_pref = "full" if (effective_limit == "full" and auto_default_var.get() == perm.DISCLOSURE_FULL) else "limited"
            result = {
                "disclosure": selected,
                "update_limit": update_limit,
                "grant": grant,
                "auto_disclosure": auto_pref,
                "title": fetched_title,
            }
        root.destroy()

    review_frame.decisions(layout, on_decline=lambda: finish(False), on_reject=lambda: finish("reject"),
                           on_execute=lambda: finish(True), execute_label="取得する")
    root.bind("<Escape>", lambda _e: finish())
    root.protocol("WM_DELETE_WINDOW", finish)
    try:
        shell.wait()
        return result
    finally:
        shell.destroy()
