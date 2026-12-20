"""Offline planning and preview, checked execution and manual application."""
import argparse
import gc
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import sqlite3

from spsheet_core import access, google, outcome as results, projects
from . import gas
from .approval import backup_sources
from .gas import GasPlan
from .changes import ChangePlan, ReviewError, ReviewRow, approval_groups, default_choices, destructive, load_plan
from .sheet_review import ReviewSelection, apply_once, settle_review, target


def target_text(plan, project, title=None, connected=True):
    """Which spreadsheet the ID points at: a same-named tab in another book must be told apart."""
    label = f"案件　{project}\n" if project else ""
    name = (title if title is not None else "（現在の値を取得すると表示します）" if connected
            else "（未接続のため表示できません）")
    return label + f"スプレッドシート　{name}\n対象ID　{plan.spreadsheet_id}"


def target_label(frame, plan, project, title=None, connected=True):
    from tkinter import ttk
    from spsheet_core import review_style as ui

    widget = ttk.Label(frame, text=target_text(plan, project, title, connected), style="Strong.TLabel",
                       wraplength=600)
    widget.pack(anchor="w", pady=(6, 0))
    ui.wrap_to(widget, frame)
    return widget


def review_page(lines, query="", page=0):
    """Return at most 100 matching review lines and the stable page bounds."""
    needle = query.casefold()
    matches = [line for line in lines if not needle or needle in (
        line.text if isinstance(line, ReviewRow) else line).casefold()]
    pages = max(1, (len(matches) + 99) // 100)
    page = min(max(page, 0), pages - 1)
    start = page * 100
    return matches[start:start + 100], start, len(matches), pages, page


def group_caption(plan, current, group, index, danger, rejected_groups):
    """One picker row: a 変更 heading from the original operation numbers, explicit labels, tab titles."""
    names = list(dict.fromkeys(current.tab_title(plan.changes[i]["sheet"]) for i in group))
    labels = list(dict.fromkeys(plan.changes[i]["group"] for i in group if "group" in plan.changes[i]))
    caption = "・".join(labels + names)
    caption = caption[:31] + "…" if len(caption) > 32 else caption
    prefix = "【却下済み】" if index in rejected_groups else "【削除・消去】" if danger else ""
    numbers = sorted(current.op_ids[i] + 1 for i in group)
    if len(numbers) == 1:
        heading = f"変更 {numbers[0]}"
    elif numbers == list(range(numbers[0], numbers[0] + len(numbers))):
        heading = f"変更 {numbers[0]}〜{numbers[-1]}（一緒に適用）"
    else:
        heading = "変更 " + "・".join(map(str, numbers)) + "（一緒に適用）"
    return f"{prefix}{heading}．{caption}"


def warning_banner(ticket, batch):
    risks = {
        "deletion_or_clear": f"削除・消去 {len(batch.deletions)} 件",
        "existing_value_overwrite": f"既存値の上書き {batch.overwrites} セル",
        "formula": "数式の入力あり",
        "rich_text_loss": f"部分書式喪失の可能性 {len(batch.rich)} セル",
    }
    danger = "deletion_or_clear" in ticket.warnings
    return danger, "確認が必要な内容　" + "　／　".join(risks[k] for k in ticket.warnings)


def review_notice(current, http, batch, ticket):
    if current.problem:
        return "選択した変更を確認できません　" + current.problem + "　選択を見直してください．"
    if current.waiting():
        return "選択に合わせて現在の値を取得しています…"
    if http is None:
        return "提案のみを表示しています．変更前のセルは適用画面で確認できます．"
    if ticket is None:
        return "適用する変更を選んでください．削除・消去は必要な場合だけ選びます．"
    if not batch.requests:
        return "入力内容が現在の値と同じです．変更はありません．"
    return "選択した変更をまとめて適用します．適用した内容は，このスプレッドシートを共有しているほかの人にも表示されます．"


def backup_available(current, backup_banned):
    return not backup_banned and bool(current.chosen) and bool(backup_sources(current.chosen))


def execute_button_text(ticket):
    return f"バックアップ {len(ticket.backups)} 枚を追加して適用" if ticket and ticket.backups else "適用する"


def review(plan, http=None, *, session=None, project=None):
    shell = _new_task_review_shell()
    if session is not None:
        # The engine records the terminal outcome before it tears down this root.
        # That keeps result persistence independent of how long a Tk window stays open.
        session.review_shell = shell
        def callback_error(_kind, exc, _traceback):
            access.record_error(exc)
            if not session.submitted and not session.error:
                session.error = "確認画面の処理に失敗しました．変更は送信していません．"
                session.reason = "review_ui"
            shell.finish(1)
        shell.root.report_callback_exception = callback_error
    try:
        return review_details(plan, http, shell=shell, session=session, project=project)
    finally:
        if session is None:
            shell.destroy()


def _new_task_review_shell():
    from spsheet_core.task_shell import TaskReviewShell
    return TaskReviewShell()


def confirm_impacts(root, ticket, spreadsheet_id, title=""):
    """Return only the exact ticket displayed in this one-time confirmation."""
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText
    from spsheet_core import review_style as ui

    dialog = tk.Toplevel(root)
    dialog.transient(root)
    dialog.title("削除の影響を追加確認")
    ui.fit_window(dialog, 760, 480, min_width=560, min_height=300)
    accepted = None

    def accept():
        nonlocal accepted
        accepted = ticket
        dialog.destroy()

    warning = ttk.Label(dialog, text=f"削除により次の構成物や参照範囲が変わるか，失われる可能性があります（{len(ticket.impacts)} 件）．",
                        wraplength=680, style="DangerStrong.TLabel")
    warning.pack(anchor="w", padx=12, pady=12)
    ui.wrap_to(warning, dialog, 32)
    footer = ttk.Frame(dialog)
    footer.pack(side="bottom", fill="x", padx=12, pady=12)
    back = ttk.Button(footer, text="変更内容に戻る", command=dialog.destroy)
    back.pack(side="left")
    ttk.Button(footer, text="影響を承認して選択した変更を適用", style="Danger.TButton", command=accept).pack(side="right")
    body = ScrolledText(dialog, wrap="char", height=12)
    body.insert("1.0", f"スプレッドシート　{title}\n対象ID　{spreadsheet_id}\n\n" + "\n\n".join(ticket.impacts))
    body.configure(state="disabled")
    body.pack(fill="both", expand=True, padx=12)
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    dialog.grab_set()
    back.focus_set()
    root.wait_window(dialog)
    return accepted


def review_details(plan, http=None, *, shell, session=None, project=None):
    """One screen: choose groups, see their current values, approve exactly what is shown.

    Only selected groups are read. A deletion the person leaves out is never observed, so its
    extra fields or permissions cannot block the rest. Each selection change reads again, and
    the approval and the future-permission choices bind to the observation on screen.
    """
    import tkinter as tk
    from tkinter import messagebox, ttk
    from spsheet_core import review_style as ui

    root = shell.root
    analyses = getattr(session, "formula_analyses", {})
    groups = approval_groups(plan, _analysis_cache=analyses) if http is not None else []
    defaults = default_choices(plan, groups)
    dangers = [not on for on in defaults]
    choosable = len(groups) > 1 or any(dangers)
    picks = [tk.BooleanVar(root, value=on) for on in defaults]
    current = ReviewSelection(plan, groups, defaults, analyses)

    def selection():
        return tuple(var.get() for var in picks)

    if http is not None and current.chosen is not None:
        chosen = current.chosen
        if session:
            session.stage = "prepare"
        try:
            if session and session.reviewed is not None and session.reviewed_plan is chosen:
                current.observed(0, session.reviewed)  # the observation that made auto-approval ineligible
            else:
                current.observed(0, target(http, chosen))
        except Exception as exc:
            if not choosable:
                raise  # nothing to deselect: stop as before, with the engine's reason
            if not isinstance(exc, ReviewError):
                access.record_error(exc)
            current.observed(0, error=exc)  # the person can deselect what failed
        if session:
            session.stage = "review"

    from spsheet_core import review_frame

    layout = shell.screen("変更内容の確認  |  spsheet", 1000 if choosable else 900, 700,
                          min_width=720 if choosable else 660, min_height=480,
                          heading="変更内容を確認" if http is not None else "提案のプレビュー（未接続）")
    frame, footer = layout.body, layout.footer
    toggle_row = ttk.Frame(layout.options)
    toggle_row.pack(fill="x")
    permission_panel = ttk.Frame(layout.options)
    permission_panel.pack(fill="x")
    perm_visible = tk.BooleanVar(root, value=False)
    perm_summary = ""
    perm_toggle = ttk.Button(toggle_row, text="＋ 次回以降の設定",
                             command=lambda: toggle_permissions())
    perm_toggle.pack(side="left")
    perm_host = ttk.Frame(permission_panel)

    def toggle_permissions():
        if perm_visible.get():
            perm_host.pack_forget()
            perm_visible.set(False)
        else:
            perm_visible.set(True)
            perm_host.pack(fill="x", pady=(4, 0))
        update_permission_caption(perm_summary)

    def update_permission_caption(summary):
        nonlocal perm_summary
        perm_summary = summary
        label = "− 次回以降の設定" if perm_visible.get() else "＋ 次回以降の設定"
        perm_toggle.configure(text=label + (f"　{summary}" if summary else ""))

    status = ttk.Label(frame, wraplength=820)
    status.pack(side="bottom", anchor="w", pady=(6, 8))
    ui.wrap_to(status, frame)

    book = target_label(layout.card, plan, project, current.title, connected=http is not None)
    book.configure(style="CardStrong.TLabel")
    book.pack_configure(pady=0)
    if getattr(session, "legacy_append_review", False):
        warning = ttk.Label(frame, style="WarnStrong.TLabel", wraplength=820,
                            text="旧版で複数のタブに追記した可能性があります．履歴と各タブの末尾を照合し，重複がないか確認してください．")
        warning.pack(anchor="w")
        ui.wrap_to(warning, frame)
    warn_banner = ttk.Frame(frame, padding=(10, 6))
    warning_label = ttk.Label(warn_banner, wraplength=820)
    warning_label.pack(anchor="w")
    ui.wrap_to(warning_label, warn_banner, 24)
    warn_anchor = ttk.Frame(frame)
    warn_anchor.pack(fill="x")

    body = ttk.Frame(frame)
    body.pack(side="top", fill="both", expand=True, pady=(10, 4))
    controls, boxes, deny_buttons = [], [], []
    backup = tk.BooleanVar(root)
    backup_box = backup_banned = None
    if http is not None and any(item["sheet"] in plan.tabs for item in plan.changes):
        # Display only: start_send checks the live rule again before sending.
        backup_banned = session is not None and session.store.mode(plan.spreadsheet_id, "create") == "禁止"
        backup_box = ttk.Checkbutton(warn_anchor, text="バックアップを追加（タブの作成が禁止されているため使えません）"
                                     if backup_banned else "バックアップを追加（選択した既存タブを変更前に複製し，非表示で保存）",
                                     variable=backup, command=lambda: toggle_backup())
        backup_box.pack(anchor="w")
        controls.append(backup_box)
    rejected_groups = set()
    if choosable:
        picker = ttk.Frame(body)
        picker.pack(side="left", fill="y", padx=(0, 10))
        summary = ttk.Label(picker, style="Strong.TLabel")
        summary.pack(anchor="w")
        bulk = ttk.Frame(picker)
        bulk.pack(fill="x", pady=(4, 6))
        for text, mode in (("すべて", "all"), ("削除・消去を除く", "safe"), ("解除", "none")):
            button = ttk.Button(bulk, text=text, command=lambda m=mode: set_all(m))
            button.pack(side="left", padx=(0, 4))
            controls.append(button)
        cards = ui.ScrollableFrame(picker)
        cards.canvas.configure(width=260)
        cards.pack(fill="both", expand=True)
        for index, (group, var, danger) in enumerate(zip(groups, picks, dangers)):
            # One hit target: the name toggles the group and shows its rows.
            row = ttk.Frame(cards.inner)
            row.pack(anchor="w", fill="x", pady=2)
            box = ttk.Checkbutton(row, variable=var, command=lambda k=index: changed(k),
                                  style="Danger.TCheckbutton" if danger else "TCheckbutton")
            box.pack(side="left", anchor="w", fill="x", expand=True)
            controls.append(box)
            boxes.append((box, group, danger))
            if session:
                deny = ttk.Button(row, text="却下",
                                  command=lambda k=index: reject_groups([k]))
                deny.pack(side="right")
                controls.append(deny)
                deny_buttons.append(deny)

    def captions():
        """Group names with live tab titles, refreshed once any read has seen them."""
        for index, (box, group, danger) in enumerate(boxes):
            box.configure(text=group_caption(plan, current, group, index, danger, rejected_groups))

    captions()
    from spsheet_core.feedback import Feedback
    feedback = Feedback(layout.options, current.feedback_labels(), toggle_parent=toggle_row) if session else None
    details = tk.Text(body, width=84, height=16, font="TkTextFont", wrap="none",
                      relief="flat", background=ui.SUBTLE, foreground=ui.INK,
                      padx=14, pady=12, spacing1=2, spacing3=4,
                      highlightthickness=1, highlightbackground=ui.LINE)
    ui.scroll_when_needed(details)
    ui.scroll_when_needed(details, "x")
    details.pack(side="left", fill="both", expand=True)
    details.tag_configure("heading", font=("TkDefaultFont", 10, "bold"), foreground=ui.BLUE)
    details.tag_configure("danger", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
    details.tag_configure("warn", background=ui.WARN_BG, foreground=ui.WARN_FG)
    details.tag_configure("excluded", foreground=ui.MUTED)

    review_lines = []
    pager = ttk.Frame(frame)
    # Packed ahead of the expanding body so a short window shrinks the text, not these controls.
    pager.pack(side="bottom", fill="x", pady=(8, 0), before=body)
    query = tk.StringVar(root)
    ttk.Label(pager, text="変更内容を検索").pack(side="left")
    search = ttk.Entry(pager, textvariable=query, width=16)
    issues_only = tk.BooleanVar(root)
    search.pack(side="left", padx=(6, 10))
    page_label = ttk.Label(pager, style="Status.TLabel")
    page_index = 0
    debounce = reading = pending = focus_group = None

    def options():
        """Future-permission choices for the plan and observation now on screen, never an older one."""
        if not session:
            return
        for child in perm_host.winfo_children():
            child.destroy()
        session.collect = None
        shown = current.approvable()
        # The choice belonged to the previous selection; say so instead of resetting silently.
        update_permission_caption("（選択が変わったため今回のみに戻しました）" if perm_summary else "")
        if shown:
            session.options(perm_host, *shown, on_choice=update_permission_caption)

    def refresh():
        reviewed = current.reviewed
        batch = reviewed.batch if reviewed else None
        ticket = reviewed.ticket if reviewed else None
        shown = current.approvable()
        if choosable:
            count = sum(1 for on in current.selected if on)
            summary.configure(text=f"選択 {count} / {len(groups)} 件")
        warn_banner.pack_forget()
        if shown and ticket and ticket.warnings:
            danger, text = warning_banner(ticket, batch)
            warn_banner.configure(style="Danger.TFrame" if danger else "Warn.TFrame")
            warning_label.configure(text=text, style="DangerStrong.TLabel" if danger else "WarnStrong.TLabel")
            warn_banner.pack(fill="x", pady=(8, 0), after=warn_anchor)
        if pending is not None:
            return
        if backup_box is not None:
            backup_box.configure(state="normal" if backup_available(current, backup_banned) else "disabled")
        status.configure(text=review_notice(current, http, batch, ticket))
        no_change = batch is not None and not batch.requests
        close.configure(text="今回は見送る" if session and not no_change else "閉じる")
        if create is not None:
            removal = batch is not None and bool(batch.deletions)
            create.configure(text=execute_button_text(ticket))
            create.configure(style="Danger.TButton" if removal else "Primary.TButton",
                             state="normal" if shown and (batch is None or batch.requests) else "disabled")

    def render_page():
        nonlocal page_index, debounce
        if debounce is not None:
            root.after_cancel(debounce)
            debounce = None
        lines = [row for row in review_lines if row.tag in ("danger", "warn")] if issues_only.get() else review_lines
        shown, start, total, pages, current_page = review_page(lines, query.get(), page_index)
        page_index = current_page
        details.configure(state="normal")
        details.delete("1.0", "end")
        operation = None
        for row in shown:
            if row.operation and row.operation != operation and row.text != row.operation:
                details.insert("end", row.operation + "　", "excluded" if row.tag == "excluded" else "heading")
            operation = row.operation
            details.insert("end", row.text + "\n", row.tag or ())
        details.configure(state="disabled")
        details.yview_moveto(0)
        first = start + 1 if total else 0
        last = start + len(shown)
        page_label.configure(text=f"{first}–{last} / {total} 行　{current_page + 1}/{pages} 頁")
        previous.configure(state="normal" if current_page else "disabled")
        following.configure(state="normal" if current_page + 1 < pages else "disabled")

    def schedule_render(*_args):
        nonlocal debounce, page_index, focus_group
        focus_group = None
        if debounce is not None:
            root.after_cancel(debounce)
        page_index = 0
        debounce = root.after(180, render_page)

    def move_page(delta):
        nonlocal page_index, focus_group
        focus_group = None
        page_index += delta
        render_page()

    def jump(index):
        nonlocal page_index
        ids = {current.op_ids[i] for i in groups[index]}
        position = next((n for n, row in enumerate(review_lines) if row.op_id in ids), 0)
        page_index = position // 100
        render_page()
        details.see(f"{position % 100 + 1}.0")

    def set_all(mode):
        for index, (var, danger) in enumerate(zip(picks, dangers)):
            var.set(index not in rejected_groups and (mode == "all" or (mode == "safe" and not danger)))
        changed()

    def show():
        options()
        captions()
        book.configure(text=target_text(plan, project, current.title, http is not None))
        review_lines[:] = current.rows()
        refresh()
        if focus_group is not None and not current.waiting():
            jump(focus_group)
        else:
            render_page()

    def toggle_backup():
        nonlocal page_index
        page_index = 0
        query.set("")
        issues_only.set(False)
        changed()

    def changed(index=None):
        nonlocal focus_group
        if index is not None:
            query.set("")
            issues_only.set(False)
        # Resolve the row after the selected group's fresh diff arrives.
        focus_group = index
        current.select(selection())
        if reading is None and current.chosen is not None:
            read_latest()
        show()

    def poll_future(future, on_done):
        if not future.done():
            root.after(50, poll_future, future, on_done)
            return
        on_done()

    def read_latest():
        # One read runs at a time. Selections made meanwhile collapse into the latest one,
        # which starts when the running read ends; closing waits for at most that one read.
        nonlocal reading
        reading = pool.submit(target, http, current.chosen, backup=backup.get())
        future, generation = reading, current.generation
        root.after(50, poll_future, future, lambda: finished(future, generation))

    def finished(future, generation):
        nonlocal reading
        reading = None
        try:
            reviewed, error = future.result(), None
        except Exception as exc:
            reviewed, error = None, exc
            if not isinstance(exc, ReviewError):
                access.record_error(exc)
        if not current.observed(generation, reviewed, error) and current.waiting():
            read_latest()
        show()

    ttk.Checkbutton(pager, text="注意だけ表示", variable=issues_only, command=schedule_render).pack(side="left")
    query.trace_add("write", schedule_render)
    root.bind("<Control-f>", lambda _: search.focus_set())
    following = ttk.Button(pager, text="次へ", command=lambda: move_page(1))
    following.pack(side="right")
    previous = ttk.Button(pager, text="前へ", command=lambda: move_page(-1))
    previous.pack(side="right", padx=(0, 6))
    page_label.pack(side="left", expand=True, anchor="w", padx=(14, 0))

    def close_review(explicit=False):
        reviewed = current.reviewed
        if session and explicit and not feedback.commit():
            return
        if session and not explicit and not feedback.discard():
            return
        if session and current.problem:
            # Closing on a selection that could not be read is a stop with its reason, not a decline.
            session.error, session.reason, session.stage = current.problem, current.reason, "prepare"
        elif session and reviewed and reviewed.batch and not reviewed.batch.requests:
            session.no_change = True
        shell.finish(result)

    def reject_groups(indices):
        if session is None or pending is not None or not feedback.commit():
            return
        indices = set(indices) - rejected_groups
        if not indices:
            return
        try:
            session.store.reject_groups(plan, [i + 1 for i in indices])
        except (sqlite3.Error, ValueError) as exc:
            access.record_error(exc)
            messagebox.showerror("却下できませんでした", "履歴の記録を確認してください．", parent=root)
            return
        rejected_groups.update(indices)
        session.denied_ops = sorted(int(current.op_ids[i]) + 1
                                    for k in rejected_groups for i in groups[k])
        session.decline_veto = True
        if len(rejected_groups) == len(groups):
            shell.finish(1)
            return
        for index in indices:
            picks[index].set(False)
            boxes[index][0].configure(state="disabled")
            deny_buttons[index].configure(state="disabled", text="却下済み")
        changed()

    result = 1 if http is not None else 0

    def submit():
        nonlocal pending, create
        shown = current.approvable()
        if pending is not None or reading is not None or shown is None:
            return
        chosen, reviewed = shown
        impact_ticket = None
        if reviewed.ticket.impacts:
            impact_ticket = confirm_impacts(root, reviewed.ticket, chosen.spreadsheet_id, reviewed.title)
            if impact_ticket is not reviewed.ticket or current.reviewed is not reviewed or pending is not None:
                return
        if session and not feedback.commit():
            return
        if session:
            session.freeze()
        for widget in controls:
            widget.configure(state="disabled")
        create.destroy()
        create = None
        close.configure(state="disabled", text="閉じる")
        status.configure(text="適用中です．このままお待ちください．")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        # Finalize cycles from earlier Tk reviews on their owning thread before
        # the executor can trigger cyclic collection while preparing the request.
        gc.collect()
        pending = pool.submit(apply_once, http, chosen, reviewed,
                              impact_ticket=impact_ticket,
                              before_send=session.before_send if session else None,
                              on_approval=session.on_approval if session else None)
        root.after(50, poll_future, pending, finish)

    def settle():
        """Consume a worker result exactly once, before touching any result widgets."""
        nonlocal result, pending
        future, pending = pending, None
        result, message = settle_review(future, session)
        return message

    def finish():
        message = settle()
        status.configure(text=message)
        root.protocol("WM_DELETE_WINDOW", shell._cancel)
        close.configure(state="normal", text="閉じる")
        shell.finish(result)

    create = None
    if http is not None:
        # refresh() turns the decline into 「閉じる」 when there is nothing to decline.
        buttons = review_frame.decisions(
            layout, on_decline=lambda: close_review(explicit=bool(session)), on_execute=submit, execute_label="適用する",
            on_reject=(lambda: reject_groups(range(len(groups)))) if session and groups else None)
        close, create = buttons["decline"], buttons["execute"]
        if "reject" in buttons:
            controls.append(buttons["reject"])
    else:
        close = ttk.Button(footer, text="閉じる", command=lambda: close_review(explicit=bool(session)))
        close.pack(side="left")
    show()
    shell._cancel = lambda: None if pending is not None else close_review()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            shell.wait()
    finally:
        if pending is not None:
            # A Tk callback may have terminated the loop while work was in flight.
            # The executor has joined; preserve the result even with no window left.
            settle()
    return result


def choose_plan():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        return filedialog.askopenfilename(parent=root, title="変更案を選択",
                                          filetypes=[("提案ファイル", "*.json")])
    finally:
        root.destroy()


RETRY_ON_RECEIVER = ("再確認は受信側の端末で人が実行してください．"
                     "受信プロセスと同じフォルダで，受信プロセスの設定がない端末から spsheet-write retry を実行します．")


def send(proposal, *, require_review=False, project=None, retry=False, new_append_after=None):
    from spsheet_core import receiver

    if receiver.enabled():
        if retry or new_append_after is not None:
            print(RETRY_ON_RECEIVER, file=sys.stderr)
            return 1
        return receiver.submit({"write": asdict(proposal), "review": require_review,
                                "project": project})
    return execute_local(proposal, require_review=require_review, project=project, retry=retry,
                         new_append_after=new_append_after)


def execute_local(proposal, *, require_review, project, report=print, retry=False,
                  new_append_after=None):
    from . import engine

    def execute(store):
        if isinstance(proposal, GasPlan):
            outcome = gas.process(store, proposal, project, retry=retry)
        else:
            outcome = engine.process(store, proposal, google.writer, require_review=require_review,
                                     project=project, retry=retry,
                                     new_append_after=new_append_after)
        message = f"結果　{outcome.message}"
        if outcome.reason:
            message += f"　理由: {results.REASONS[outcome.reason]}"
        if outcome.unselected_count and outcome.effect in ("applied", "exported"):
            selected_shown, unselected_shown = outcome.selected_count, outcome.unselected_count
            if isinstance(proposal, ChangePlan) and outcome.applied_ops:
                # Report the picker rows applied, not the operations inside them; the
                # JSON counts (selected_count / proposed_count) stay operation-based.
                all_groups = approval_groups(proposal)
                group_of = {op + 1: at for at, group in enumerate(all_groups) for op in group}
                selected_shown = len({group_of[op] for op in outcome.applied_ops if op in group_of})
                unselected_shown = len(all_groups) - selected_shown
            message += f"　選択 {selected_shown} 件，未選択 {unselected_shown} 件"
        if outcome.applied_ops:
            message += "　適用した原案番号 " + ", ".join(map(str, outcome.applied_ops))
        if outcome.grant_result in ("failed", "conflict"):
            message += "　今後の許可は保存されていません．今回の変更は再送しないでください．"
        if outcome.stage:
            message += f"　段階: {results.STAGES[outcome.stage]}"
        code = results.finish(outcome)
        report(message)
        return code

    return access.run(execute, store_class=engine.Store, report=report)


def _plan_argparse_hint(error):
    """Map plan CLI argparse failures to safe fixed hints without echoing raw arguments."""
    for token, text in (
        ("-o/--output", "提案の保存先を -o/--output で指定してください．"),
        ("--send-for-review", "--send と --send-for-review は同時に指定できません．"),
        ("--send", "--send と --send-for-review は同時に指定できません．"),
        ("--project", "--project の案件名を確認してください．"),
        ("--changes", "--changes に下書きJSONファイルを指定してください．"),
        ("unrecognized arguments", "plan で使えない引数が指定されています．--help で引数を確認してください．"),
    ):
        if token in error:
            return text
    return "plan の必須引数と指定形式を確認してください．"


def _plan_draft_hint(exc):
    # Only the closed draft compiler supplies these messages. Never echo parser or I/O errors.
    if isinstance(exc, ReviewError) and exc.reason == "request_invalid":
        return str(exc)
    return "下書きJSONの項目と値を確認してください．"


def main(argv=None, *, expected_ref=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if results.json_requested(argv):
        return results.run_json("write", lambda: _main(argv, expected_ref=expected_ref))
    return _main(argv, expected_ref=expected_ref)


def _main(argv, *, expected_ref=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-write", description="スプレッドシートの変更を提案・確認・適用します．")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="オフラインで変更案を保存", allow_abbrev=False)
    plan.add_argument("--result-format", choices=("json",), help="機械可読の結果を1行で表示")
    projects.add_project_option(plan)
    delivery = plan.add_mutually_exclusive_group()
    delivery.add_argument("--send", action="store_true", help="許可設定に従って変更案を適用する")
    delivery.add_argument("--send-for-review", action="store_true", help="許可済みの変更も，今回は人の確認を経て適用する")
    plan.description = "--changes と -o が必須です．GASの変更案には --project も必要です．"
    plan.add_argument("--changes", required=True, help="Sheets または GAS の変更案を記述したJSONファイル．既存タブの固定範囲・表示・タブ色には sheet_id:番号 を使えます．checks には照合専用の範囲を指定します")
    plan.add_argument("-o", "--output", required=True,
                      help="保存する提案ファイル名（既存ファイルは上書きしない）")
    commands.add_parser("review", help="提案だけをオフラインで確認").add_argument(
        "file", type=Path, help="提案ファイル")
    commands.add_parser("apply", help="人が接続先と提案を確認して適用").add_argument(
        "file", type=Path, nargs="?", help="提案ファイル．省略時は画面で選ぶ")
    retry_parser = commands.add_parser("retry", help="適用前に停止した変更の再確認，または人による追記の再入力")
    retry_parser.add_argument("file", type=Path, help="前回と同じ提案ファイル")
    retry_parser.add_argument("--new-append", action="store_true",
                              help="--after-attempt と併用し，指定した依頼で適用済みの追記と同じ内容を人が再入力する")
    retry_parser.add_argument("--after-attempt", help="直前に適用した追記の履歴IDを指定します（--new-append と併用）")
    plan_json = results.request_ref.get() is not None and argv[:1] == ["plan"]
    if plan_json:
        import contextlib
        import io
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                args = vars(parser.parse_args(argv))
        except SystemExit as exc:
            if exc.code == 2:
                line = err.getvalue().rstrip().rpartition("\n")[2]
                return results.finish(results.Outcome("invalid", reason="write_arguments_invalid",
                                                      stage="prepare", hint=_plan_argparse_hint(line)))
            raise
    else:
        args = vars(parser.parse_args(argv))
    command = args.pop("command")

    def plan_invalid(message, hint):
        if results.request_ref.get() is not None:
            return results.finish(results.Outcome("invalid", reason="write_arguments_invalid",
                                                  stage="prepare", hint=hint))
        parser.error(message)

    try:
        if command == "plan":
            args.pop("result_format")
            path = args.pop("output")
            require_review = args.pop("send_for_review")
            sending = args.pop("send") or require_review
            source = args.pop("changes")
            project = args.pop("project")
            try:
                if project:
                    path = projects.json_path(project, "changes", path)
                    source = projects.json_path(project, "changes", source)
                else:
                    path = Path(path)
                    source = Path(source)
            except ValueError as exc:
                return plan_invalid(str(exc), "--project またはファイル名（--changes / -o）の指定を確認してください．")
            try:
                proposal = load_plan(source)
            except FileNotFoundError:
                return plan_invalid("提案ファイルを読み書きできません．",
                                    "--changes で指定した下書きファイルが見つかりません．")
            except ValueError as exc:
                return plan_invalid(str(exc), _plan_draft_hint(exc))
            if isinstance(proposal, GasPlan):
                if not project:
                    return plan_invalid("GASの変更案には --project が必要です．",
                                        "GASの変更案には --project が必要です．")
                try:
                    proposal = gas.with_base(project, proposal)
                except ReviewError as exc:
                    if results.request_ref.get() is None:
                        raise
                    hint = ("受信プロセスを使ってGASの変更案を作成するには，--verify で得た public_artifact_ref.sha256 "
                            "を下書きの manifest に指定してください．"
                            if exc.reason == "write_arguments_invalid" else None)
                    return results.finish(results.Outcome("invalid", reason=exc.reason, stage="prepare",
                                                          proposed_count=len(proposal.edits), hint=hint))
            try:
                proposal.save(path)
            except FileExistsError:
                return plan_invalid("同名のファイルがあります．別の保存先を指定してください．",
                                    "保存先に同名のファイルがあります．-o/--output に別のファイル名を指定してください．")
            except ValueError as exc:
                return plan_invalid(str(exc), _plan_draft_hint(exc))
            except OSError:
                if results.request_ref.get() is not None:
                    return results.finish(results.Outcome("invalid", reason="local_io", stage="prepare"))
                parser.error("提案ファイルを読み書きできません．")
            if isinstance(proposal, GasPlan):
                names = "・".join(dict.fromkeys(edit["file"] for edit in proposal.edits))
                print(f"GASの変更 {len(proposal.edits)} 件（{names}）")
            else:
                try:
                    change_groups = approval_groups(proposal)
                except Exception as exc:  # Display counts only: fall back to one row per change.
                    access.record_error(exc)
                    change_groups = [[index] for index in range(len(proposal.changes))]
                count = sum(any(destructive(proposal.changes[i], proposal.tabs) for i in group)
                            for group in change_groups)
                print(f"変更 {len(change_groups)} 件（削除・消去を含む {count} 件）")
            print(f"提案の保存先　{path.resolve()}")
        else:
            path = args["file"]
            if path is None:
                try:
                    selected = choose_plan()
                except Exception:
                    parser.error("画面を開けません．デスクトップ環境で実行してください．")
                if not selected:
                    return 1
                path = Path(selected)
            proposal = load_plan(path)
    except FileExistsError:
        parser.error("同名のファイルがあります．別の保存先を指定してください．")
    except OSError:
        if command == "plan" and results.request_ref.get() is not None:
            return results.finish(results.Outcome("invalid", reason="local_io", stage="prepare"))
        parser.error("提案ファイルを読み書きできません．")
    except ValueError as exc:
        parser.error(str(exc))
    if command == "plan":
        if sending:
            return send(proposal, require_review=require_review,
                        project=project.name if project else None)
        print("原本には未適用です．" if isinstance(proposal, GasPlan) else "シートには未接続・未適用です．")
        print("人がターミナルで次のコマンドを実行し，提案ファイルを選んでください．")
        print("uv run --locked --no-sync spsheet-write apply")
        return results.finish(results.Outcome("proposal_saved"))
    if command == "apply":
        return send(proposal, require_review=True, project=projects.proposal_project(path))
    if command == "retry":
        if expected_ref is not None:
            from .engine import fingerprint
            if fingerprint(proposal) != expected_ref:
                parser.error("選択した履歴と変更案が一致しません．元の提案ファイルを選択してください．")
        new_append = args["new_append"]
        prior_attempt = args["after_attempt"]
        if new_append != (prior_attempt is not None):
            parser.error("--new-append と --after-attempt は同時に指定してください．")
        if new_append:
            if not isinstance(proposal, ChangePlan):
                parser.error("追記の再入力にはセル変更案を指定してください．")
            return send(proposal, require_review=True, project=projects.proposal_project(path),
                        new_append_after=prior_attempt)
        return send(proposal, require_review=True, project=projects.proposal_project(path), retry=True)
    if isinstance(proposal, GasPlan):
        print(proposal.summary())
        return 0
    try:
        return review(proposal, None, project=projects.proposal_project(path))
    except ReviewError as exc:
        print(exc, file=sys.stderr)
    except Exception:
        print("確認画面を開けません．画面を表示できる環境で実行してください．", file=sys.stderr)
    return 1
