"""Tk confirmation screen for choosing a structure read's disclosure level."""

from __future__ import annotations

import time


def structure_unsaved_items(
    *, choice, initial_choice="limited", allow_manage=False, auto_grant="once", feedback_texts=(), feedback_sent=False
):
    """Items that closing the structure disclosure screen without fetching would lose."""
    from spsheet_core import task_shell

    return task_shell.unsaved_items(
        selection_changed=choice != initial_choice,
        future_permission=bool(allow_manage and auto_grant == "allow"),
        feedback_texts=feedback_texts,
        feedback_sent=feedback_sent,
    )


def _choose_structure_disclosure(
    project,
    spreadsheet_id,
    *,
    auto_level=None,
    title="",
    reviewed_cells=None,
    allow_manage=False,
    auto_fetch_title=True,
    reason=None,
    detail_requested=False,
    granted=None,
):
    """Confirm a structure read, choosing this run's level only.

    ``granted`` is the expiry of a standing permission (0 for none) that a rejection would withdraw.
    """
    import tkinter as tk
    from tkinter import ttk

    from spsheet_core import access_scopes
    from spsheet_core import permissions as perm
    from spsheet_core import review_style as ui

    auto_level = auto_level or "limited"
    from spsheet_core.task_shell import TaskReviewShell

    shell = TaskReviewShell()
    root = shell.root
    root.title("数式・設定の取得  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 720, 660, min_width=540, min_height=460)

    from spsheet_core import review_frame

    outer = ttk.Frame(root, padding=(16, 10))
    outer.pack(fill="both", expand=True)
    layout = review_frame.build(
        outer, "AIに渡す数式・設定を確認", [(f"案件　{project}", "CardStrong.TLabel")], scroll=True
    )
    frame, card, options, toggles = layout.body, layout.card, layout.options, layout.toggles
    header_title = layout.title_widget
    compact_state = {"short": False}

    def sync_compact_header(_event=None):
        try:
            height = root.winfo_height()
        except tk.TclError:
            return
        if height <= 1:
            return
        short = height < ui.px(root, 520)
        if short == compact_state["short"]:
            return
        compact_state["short"] = short
        if header_title is not None:
            if short:
                if header_title.winfo_manager():
                    header_title.pack_forget()
                card.pack_configure(pady=(0, 3))
                card.configure(padding=(8, 4))
            else:
                if not header_title.winfo_manager():
                    header_title.pack(anchor="w", before=card)
                card.pack_configure(pady=(4, 6))
                card.configure(padding=(10, 6))

    outer.bind("<Configure>", sync_compact_header, add="+")

    layout.card.pack_configure(pady=(4, 6))
    layout.card.configure(padding=(10, 6))
    title_var = tk.StringVar(
        root,
        value=f"ファイル名　{title}"
        if title
        else ("ファイル名　読み込み中…" if auto_fetch_title else "ファイル名　（未取得）"),
    )
    ttk.Label(card, textvariable=title_var, style="Card.TLabel", wraplength=ui.px(card, 540)).pack(
        anchor="w", pady=(3, 0)
    )
    ttk.Label(card, text=f"対象ID　{spreadsheet_id}", style="CardHint.TLabel", wraplength=ui.px(card, 540)).pack(
        anchor="w", pady=(2, 0)
    )
    if reviewed_cells:
        ttk.Label(
            card,
            text=f"結合する共有済みセル　{reviewed_cells.name}",
            style="CardHint.TLabel",
            wraplength=ui.px(card, 540),
        ).pack(anchor="w", pady=(2, 0))
    for label in card.winfo_children():
        if isinstance(label, ttk.Label):
            ui.wrap_to(label, card, 28)

    if reason:
        badge = "シート名や文字も共有する希望" if detail_requested else ""
        reason_box, _reason_text, _reason_toggle = review_frame.reason_block(
            frame,
            reason,
            badge=badge,
            collapsed_lines=3,
            max_lines=8,
        )
        reason_box.pack(fill="x", pady=(0, 6))

    # Disclosure level for THIS run (always starts masked; marks AI's requested choice).
    preferred = "full" if detail_requested else "limited"
    level_box = ttk.LabelFrame(frame, text="今回共有する内容", padding=(10, 6))
    level_box.pack(fill="x", pady=(0, 4))
    choice = tk.StringVar(root, value="limited")
    for value, heading, example, tip, pad in (
        (
            "limited",
            "シート名や文字を伏せる（今回のみ）",
            '例：=IF(B2="•••",0,C2)',
            "タブ名は仮名になり，文字列・設定値も伏せます．",
            0,
        ),
        (
            "full",
            "シート名や文字も共有する（今回のみ）",
            '例：=IF(B2="返品",0,C2)',
            "タブ名・文字列・設定値もそのまま共有します．",
            6,
        ),
    ):
        row = ttk.Frame(level_box)
        row.pack(fill="x", anchor="w", pady=(pad, 0))
        radio = ttk.Radiobutton(row, text=heading, variable=choice, value=value)
        radio.pack(side="left")
        ui.tooltip(radio, tip)
        if value == preferred:
            badge_style = "WarnStrong.TLabel" if detail_requested else "Proposal.TLabel"
            ttk.Label(row, text="AIの希望", style=badge_style, padding=(6, 0)).pack(side="left", padx=(6, 0))
        desc_label = ttk.Label(level_box, text=example, style="Hint.TLabel", wraplength=ui.px(level_box, 440))
        desc_label.pack(anchor="w", padx=(22, 0))
        ui.wrap_to(desc_label, level_box, 48)

    banner = ttk.Frame(level_box, style="Card.TFrame", padding=(8, 4))
    banner.pack(fill="x", pady=(6, 0))
    banner_text = tk.StringVar(root)
    banner_label = ttk.Label(banner, textvariable=banner_text, style="CardHint.TLabel", wraplength=ui.px(banner, 520))
    banner_label.pack(anchor="w")
    ui.wrap_to(banner_label, banner, 24)
    banner_tip = lambda: (
        "入力規則のヘルプテキストは伏せます．" if choice.get() == "full" else "安全に解析できない数式は全文を伏せます．"
    )
    ui.tooltip(banner, banner_tip)
    ui.tooltip(banner_label, banner_tip)

    # Separate management-level policy controls (optional, normal reads only)
    auto_grant_var = tk.StringVar(root, value="once")
    grant_duration_var = tk.StringVar(root, value="30日")
    auto_default_var = tk.StringVar(root, value=perm._disclosure_label(auto_level))
    policy_sub_controls = []

    toggle_row = ttk.Frame(toggles)
    toggle_row.pack(fill="x", pady=(6, 0))
    policy_summary_var = tk.StringVar(root, value="")
    policy_summary_label = ttk.Label(
        toggles, textvariable=policy_summary_var, style="Hint.TLabel", wraplength=ui.px(toggles, 480)
    )
    ui.wrap_to(policy_summary_label, toggles, 8)
    policy_box = None
    if allow_manage:

        def toggle_policy():
            if policy_box.winfo_manager():
                policy_box.pack_forget()
            else:
                if feedback.row.winfo_manager():
                    feedback.set_visible(False)
                pack_kw = {"fill": "x", "pady": (2, 2)}
                if feedback.frame.winfo_manager():
                    pack_kw["before"] = feedback.frame
                policy_box.pack(**pack_kw)
            sync_ui()

        toggle = ttk.Button(toggle_row, command=toggle_policy)
        toggle.pack(side="left")
        ui.tooltip(toggle, "通常依頼で毎回確認するか，期限付きで自動承認するかを設定します．")
        policy_box = ttk.LabelFrame(options, text="次回からの自動承認", padding=(10, 4))

        grant_row = ttk.Frame(policy_box)
        grant_row.pack(fill="x")
        ttk.Radiobutton(
            grant_row,
            variable=auto_grant_var,
            value="once",
            text="次回も毎回確認する",
        ).pack(side="left")
        ttk.Radiobutton(
            grant_row,
            variable=auto_grant_var,
            value="allow",
            text="次回から確認なしで自動承認する",
        ).pack(side="left", padx=(12, 0))
        sub_box = ttk.Frame(policy_box, padding=(12, 2, 0, 0))
        sub_box.pack(fill="x")
        dur_row = ttk.Frame(sub_box)
        dur_row.pack(fill="x")
        ttk.Label(dur_row, text="期限", style="Hint.TLabel").pack(side="left", padx=(0, 8))
        dur_group, dur_buttons = ui.segmented_choice(dur_row, grant_duration_var, list(perm.DURATIONS))
        dur_group.pack(side="left")
        policy_sub_controls.extend(dur_buttons[duration] for duration in perm.DURATIONS)
        auto_row = ttk.Frame(sub_box)
        auto_row.pack(fill="x", pady=(4, 0))
        ttk.Label(auto_row, text="自動承認する内容", style="Hint.TLabel").pack(side="left", padx=(0, 8))
        auto_choices = (perm.DISCLOSURE_LIMITED, perm.DISCLOSURE_FULL)
        auto_group, auto_buttons = ui.segmented_choice(
            auto_row, auto_default_var, [(label, label) for label in auto_choices]
        )
        auto_group.pack(side="left")
        policy_sub_controls.extend(auto_buttons[label] for label in auto_choices)

    from spsheet_core.feedback import Feedback

    feedback = Feedback(options, toggle_parent=toggle_row)
    if policy_box is not None:
        base_set_visible = feedback.set_visible

        def set_feedback_visible(visible):
            if visible and policy_box.winfo_manager():
                policy_box.pack_forget()
                sync_ui()
            base_set_visible(visible)

        feedback.set_visible = set_feedback_visible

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
        banner_text.set(
            banner_text.get()
            + (" 結合した共有済みの値とシート名も含みます．" if reviewed_cells else " 通常のセル値は含まれません．")
        )
        if policy_sub_controls:
            allowing = auto_grant_var.get() == "allow"
            toggle.configure(text=("− " if policy_box.winfo_manager() else "＋ ") + "次回からの自動承認")
            if allowing and not policy_box.winfo_manager():
                policy_summary_var.set(f"自動承認　{auto_default_var.get()}・{grant_duration_var.get()}")
                if not policy_summary_label.winfo_manager():
                    policy_summary_label.pack(anchor="w", pady=(2, 0))
            else:
                policy_summary_var.set("")
                if policy_summary_label.winfo_manager():
                    policy_summary_label.pack_forget()
            # The future auto range is the person's explicit choice above.
            state = "normal" if allowing else "disabled"
            for control in policy_sub_controls:
                control.configure(state=state)

    choice.trace_add("write", sync_ui)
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

    def confirm_close(*, feedback_sent=False):
        if getattr(shell, "committed", False):
            return True
        from spsheet_core import task_shell

        feedback_texts = feedback.pending_texts()
        items = structure_unsaved_items(
            choice=choice.get(),
            allow_manage=allow_manage,
            auto_grant=auto_grant_var.get(),
            feedback_texts=feedback_texts,
            feedback_sent=feedback_sent,
        )
        consequence = ""
        if feedback_sent:
            consequence = (
                "今回は取得せずに終了します．入力したAIへのメッセージは送信されます．"
                if feedback_texts
                else "今回は取得せずに終了します．"
            )
        return task_shell.confirm_discard(root, items, title="入力を破棄", consequence=consequence)

    def finish(accepted=None):
        nonlocal result
        if accepted is False:
            if getattr(shell, "committed", False) or getattr(shell, "_cancelling", False):
                return
            shell._cancelling = True
            try:
                if not confirm_close(feedback_sent=True):
                    return
                if not feedback.commit():
                    return
                shell.mark_committed()
                root.destroy()
            finally:
                shell._cancelling = False
            return
        if accepted == "reject" and not review_frame.confirm_reject(root, reject_effect):
            return
        if not feedback.commit():
            return
        if accepted == "reject":
            result = {"rejected": True}
        elif accepted:
            selected = choice.get()
            grant = None
            auto_pref = None
            if allow_manage and auto_grant_var.get() == "allow":
                grant = ("許可", perm.expiry(grant_duration_var.get()))
                auto_pref = "full" if auto_default_var.get() == perm.DISCLOSURE_FULL else "limited"
            result = {
                "disclosure": selected,
                "grant": grant,
                "auto_disclosure": auto_pref,
                "title": fetched_title,
            }
        shell.mark_committed()
        root.destroy()

    def close_confirmed():
        feedback.clear()
        shell.mark_committed()
        root.destroy()

    reject_effect = "このファイルの数式・設定の取得を，管理画面で解除するまで止めます．"
    if granted is not None:
        until = time.strftime("期限 %Y-%m-%d %H:%M", time.localtime(granted)) if granted else "無期限"
        reject_effect += (
            f"\n確認なしで取得する今の許可（{until}，{perm._disclosure_label(auto_level)}）も取り消し，"
            "「確認」に戻します．\n今回の希望だけを断るときは「今回は見送る」を使います．許可は変わりません．"
        )
    buttons = review_frame.decisions(
        layout,
        on_decline=lambda: finish(False),
        on_reject=lambda: finish("reject"),
        on_execute=lambda: finish(True),
        execute_label="取得する",
        reject_effect=reject_effect,
    )
    ui.tooltip(buttons["execute"], "選んだ範囲で今回の数式・設定を取得します．")
    shell.bind_window(close_confirmed, before_cancel=lambda: confirm_close(feedback_sent=False))
    try:
        shell.wait()
        return result
    finally:
        shell.destroy()
