"""Offline planning and preview, checked execution and manual application."""
import argparse
import gc
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import sys

from spsheet_core import access, google, outcome as results, projects
from . import gas
from .gas import GasPlan
from .plan import FUNCTIONS, Plan
from .approval import approve, issue, validate
from .changes import (ChangePlan, ReviewError, ReviewRow, Reviewed, SendRejected, approval_groups, compile_changes,
                      describe, destructive, load_plan, observe, selected_plan, snapshot)

UNSENT = "適用直前の照合または送信の準備に失敗しました．変更は送信していません．通信と履歴の保存先を確認してください．"


def target(http, plan, *, allocations=None, allocation=None):
    if isinstance(plan, ChangePlan):
        reviewed = snapshot(http, plan, allocations=allocations)
        return reviewed._replace(ticket=issue(plan, reviewed, allocation=allocation))
    meta = observe(http, plan.spreadsheet_id)
    tabs = [sheet["properties"] for sheet in meta["sheets"]]
    if any(tab["title"].casefold() == plan.title.casefold() for tab in tabs):
        raise ReviewError("同名のタブがあります．既存タブは変更しません．")
    source = next((tab for tab in tabs if tab.get("sheetId", 0) == plan.source_id), None)
    if not source or source["title"] != plan.source or source.get("sheetType") != "GRID":
        raise ReviewError("元タブのID・名前・種類が一致しません．構造を再取得してください．")
    grid = source["gridProperties"]
    _, top, right, bottom = plan.bounds
    if (bottom or top + 1) > grid["rowCount"] or right > grid["columnCount"]:
        raise ReviewError("元タブの大きさを超えています．参照範囲を確認してください．")
    reviewed = Reviewed(meta["properties"]["title"], meta)
    return reviewed._replace(ticket=issue(plan, reviewed, allocation=allocation))


def send_batch(http, spreadsheet_id, body):
    try:
        if isinstance(http, google.HTTPClient):
            google.batch_update_bytes(http, spreadsheet_id, body)
        else:
            import json
            http.batch_update(spreadsheet_id, json.loads(body))
    except Exception as exc:
        status = google.rejected_status(exc)
        if status is None:
            raise
        raise SendRejected(status) from None


def apply_once(http, plan, reviewed, *, before_send=None, on_approval=None, approval_origin="human"):
    reviewed = Reviewed.from_value(reviewed)
    if reviewed.ticket is None:
        raise ReviewError("承認対象の観測がありません．再レビューしてください．")
    approved = approve(reviewed.ticket, approval_origin)
    if on_approval:
        on_approval(approved)
    if isinstance(plan, ChangePlan):
        if approved.ticket.payload == b'{"requests":[]}':
            return None
        fresh = target(http, plan, allocations=dict(approved.ticket.allocations))
        gid = fresh.batch.gid
    else:
        fresh = target(http, plan, allocation=approved.ticket.allocation)
        gid = approved.ticket.allocation
    try:
        payload = validate(approved, plan, fresh)
    except ReviewError:
        raise
    except ValueError:
        raise ReviewError(results.REASONS["approval_mismatch"], reason="approval_mismatch") from None
    google.prepare_write(http, plan.spreadsheet_id)
    if before_send:
        before_send(plan, reviewed)
    send_batch(http, plan.spreadsheet_id, payload)
    return gid


def target_label(frame, plan, project):
    from tkinter import ttk
    from spsheet_core import review_style as ui

    label = f"案件　{project}\n" if project else ""
    widget = ttk.Label(frame, text=label + f"対象ID　{plan.spreadsheet_id}", style="Strong.TLabel",
                       wraplength=600)
    widget.pack(anchor="w", pady=(6, 0))
    ui.wrap_to(widget, frame)


def review_page(lines, query="", page=0):
    """Return at most 100 matching review lines and the stable page bounds."""
    needle = query.casefold()
    matches = [line for line in lines if not needle or needle in (
        line.text if isinstance(line, ReviewRow) else line).casefold()]
    pages = max(1, (len(matches) + 99) // 100)
    page = min(max(page, 0), pages - 1)
    start = page * 100
    return matches[start:start + 100], start, len(matches), pages, page


def choose_changes(plan, groups, defaults, *, session=None, project=None, shell=None):
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    if shell:
        root = shell.root
        frame, footer = shell.screen("変更を選択  |  spsheet", 880, 640, min_width=640, min_height=460)
    else:
        root = tk.Tk()
        root.title("変更を選択  |  spsheet")
        ui.configure(root)
        ui.fit_window(root, 880, 640, min_width=640, min_height=460)
        frame = ttk.Frame(root, padding=(20, 14))
        frame.pack(fill="both", expand=True)
        footer = ttk.Frame(frame)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(frame, side="bottom", pady=(8, 0))

    ttk.Label(frame, text="適用する変更を選択", style="Title.TLabel").pack(anchor="w")
    target_label(frame, plan, project)
    purpose = ttk.Label(frame, text=plan.purpose, wraplength=780)
    purpose.pack(anchor="w", pady=(6, 2))
    hint = ttk.Label(frame, text="関連する操作はまとめて選べます．削除・消去を含む項目は必要な場合だけ選んでください．既存値は次の画面で確認できます．",
                     style="Hint.TLabel", wraplength=780)
    hint.pack(anchor="w")
    ui.wrap_to(purpose, frame)
    ui.wrap_to(hint, frame, 64)

    choices = []
    dangers = []
    result = None

    def set_all(mode):
        for var, is_danger in zip(choices, dangers):
            if mode == "all":
                var.set(True)
            elif mode == "safe":
                var.set(not is_danger)
            else:
                var.set(False)
        refresh()

    # Bulk selection toolbar
    bulk = ttk.Frame(frame)
    bulk.pack(fill="x", pady=(10, 6))
    ttk.Button(bulk, text="すべて選択", command=lambda: set_all("all")).pack(side="left")
    ttk.Button(bulk, text="削除・消去を除いて選択", style="Soft.TButton",
               command=lambda: set_all("safe")).pack(side="left", padx=6)
    ttk.Button(bulk, text="すべて解除", style="Plain.TButton",
               command=lambda: set_all("none")).pack(side="left")
    summary_var = tk.StringVar(root)
    ttk.Label(bulk, textvariable=summary_var, style="Strong.TLabel").pack(side="right")

    scroller = ui.ScrollableFrame(frame)
    scroller.pack(fill="both", expand=True, pady=(4, 4))
    body = scroller.inner

    def refresh():
        count = sum(len(g) for g, checked in zip(groups, choices) if checked.get())
        danger_sel = sum(1 for d, checked in zip(dangers, choices) if d and checked.get())
        summary = f"選択中：{count} 操作" + (f"（うち削除・消去あり {danger_sel} グループ）" if danger_sel else "")
        summary_var.set(summary)
        next_button.configure(state="normal" if count else "disabled", text=f"選択内容を確認（{count} 件）")

    def proceed():
        nonlocal result
        result = [var.get() for var in choices]
        if shell:
            shell.finish(result)
        else:
            root.destroy()

    lines = compile_changes(plan).lines
    for indices, default in zip(groups, defaults, strict=True):
        var = tk.BooleanVar(root, value=default)
        choices.append(var)
        names = list(dict.fromkeys(plan.changes[i]["sheet"] for i in indices))
        danger = any(destructive(plan.changes[i]) for i in indices)
        dangers.append(danger)
        labels = list(dict.fromkeys(plan.changes[i]["group"] for i in indices if "group" in plan.changes[i]))
        title = "・".join(labels + names)
        if len(title) > 48:
            title = title[:47] + "…"
        caption = ("【削除・消去あり】 " if danger else "") + title
        card = ttk.Frame(body, style="Danger.TFrame" if danger else "Card.TFrame", padding=(12, 8))
        card.pack(fill="x", pady=(0, 8))
        ttk.Checkbutton(
            card, text=caption, variable=var, command=refresh,
            style="Danger.TCheckbutton" if danger else "Card.TCheckbutton",
        ).pack(anchor="w")
        detail_lines = "\n".join("・" + lines[i] for i in indices)
        detail = ttk.Label(
            card, text=detail_lines,
            style="Danger.TLabel" if danger else "CardHint.TLabel",
            wraplength=760, justify="left",
        )
        detail.pack(anchor="w", padx=(22, 0), pady=(4, 0))
        ui.wrap_to(detail, card, 44)

    def cancel():
        if shell:
            shell.finish(None)
        else:
            root.destroy()

    ttk.Button(footer, text="今回は見送る" if session else "閉じる", command=cancel).pack(side="left")
    next_button = ttk.Button(footer, style="Primary.TButton", command=proceed)
    next_button.pack(side="right")
    refresh()
    if shell:
        shell._cancel = cancel
        return shell.wait()
    root.bind("<Escape>", lambda _e: root.destroy())
    if session:
        root.wait_window(root)
    else:
        root.mainloop()
    return result


def review(plan, http=None, *, session=None, project=None):
    options = {"session": session, "project": project}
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
        if not isinstance(plan, ChangePlan) or http is None:
            return review_details(plan, http, shell=shell, **options)
        groups = approval_groups(plan)
        choices = [not any(destructive(plan.changes[i]) for i in group) for group in groups]
        if choices == [True]:
            return review_details(plan, http, shell=shell, **options)
        while True:
            choices = choose_changes(plan, groups, choices, shell=shell, **options)
            if not choices:
                return 1
            result = review_details(selected_plan(plan, groups, choices), http, can_return=True,
                                    shell=shell, **options)
            if result is not None:
                return result
    finally:
        if session is None:
            shell.destroy()


def _new_task_review_shell():
    from spsheet_core.task_shell import TaskReviewShell
    return TaskReviewShell()


def review_details(plan, http=None, *, can_return=False, session=None, project=None, shell=None):
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    if http is None:
        reviewed = None
    elif session and session.reviewed is not None and session.reviewed_plan is plan:
        reviewed = session.reviewed
    else:
        if session:
            session.stage = "prepare"
        reviewed = target(http, plan)
        if session:
            session.stage = "review"
    batch = reviewed.batch if reviewed else None
    if shell:
        root = shell.root
        frame, footer = shell.screen("変更内容の確認  |  spsheet", 900, 700,
                                     min_width=660, min_height=480)
    else:
        root = tk.Tk()
        root.title("変更内容の確認  |  spsheet")
        ui.configure(root)
        ui.fit_window(root, 900, 700, min_width=660, min_height=480)
        frame = ttk.Frame(root, padding=(20, 14))
        frame.pack(fill="both", expand=True)
        footer = ttk.Frame(frame)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(frame, side="bottom", pady=(8, 0))

    if session and (not batch or batch.requests):
        perm_host = ttk.Frame(frame)
        perm_host.pack(side="bottom", fill="x")
        session.options(perm_host, plan, reviewed)

    status = ttk.Label(frame, wraplength=820, text=(
        "新しいタブにピボットテーブルを作成します．既存タブは変更しません．\n"
        "分類に使う列の値と集計結果は，このファイルの閲覧者にも表示されます．"))
    if isinstance(plan, ChangePlan):
        notice = "提案のみを表示しています．変更前のセルは適用画面で確認できます．"
        if batch:
            notice = "選択した変更をまとめて適用します．適用した内容は，このファイルを共有しているほかの人にも表示されます．"
            if not batch.requests:
                notice = "入力内容が現在の値と同じです．変更はありません．"
            if batch.deletions:
                notice += " 削除を含みます．"
        status.configure(text=notice)
    status.pack(side="bottom", anchor="w", pady=(6, 8))
    ui.wrap_to(status, frame)

    heading = "変更内容を確認" if reviewed else "提案のプレビュー（未接続）"
    ttk.Label(frame, text=heading, style="Title.TLabel").pack(anchor="w")
    target_label(frame, plan, project)

    # Risk highlight banner when destructive / formula / rich-text / overwrite changes exist
    if batch and (batch.deletions or batch.formulas or batch.rich or batch.overwrites):
        warning_kinds = set(reviewed.ticket.warnings) if reviewed.ticket else set()
        risks = []
        if "deletion_or_clear" in warning_kinds or batch.deletions:
            risks.append(f"削除・消去 {len(batch.deletions)} 件")
        if "existing_value_overwrite" in warning_kinds or batch.overwrites:
            risks.append(f"既存値の上書き {batch.overwrites} セル")
        if "formula" in warning_kinds or batch.formulas:
            risks.append("数式の入力あり")
        if "rich_text_loss" in warning_kinds or batch.rich:
            risks.append(f"部分書式喪失の可能性 {len(batch.rich)} セル")
        is_danger = "deletion_or_clear" in warning_kinds or bool(batch.deletions)
        warn_banner = ttk.Frame(frame, style="Danger.TFrame" if is_danger else "Warn.TFrame", padding=(10, 6))
        warn_banner.pack(fill="x", pady=(8, 0))
        warning_label = ttk.Label(
            warn_banner,
            text="確認が必要な内容　" + "　／　".join(risks),
            style="DangerStrong.TLabel" if is_danger else "WarnStrong.TLabel",
            wraplength=820,
        )
        warning_label.pack(anchor="w")
        ui.wrap_to(warning_label, warn_banner, 24)

    body = ttk.Frame(frame)
    body.pack(side="top", fill="both", expand=True, pady=(10, 4))
    details = tk.Text(body, width=84, height=16, font="TkTextFont", wrap="none",
                      relief="flat", background=ui.SUBTLE, foreground=ui.INK,
                      padx=12, pady=10, spacing3=4,
                      highlightthickness=1, highlightbackground=ui.LINE)
    ui.scroll_when_needed(details)
    ui.scroll_when_needed(details, "x")
    details.pack(side="left", fill="both", expand=True)
    details.tag_configure("heading", font=("TkDefaultFont", 10, "bold"), foreground=ui.BLUE)
    details.tag_configure("danger", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
    details.tag_configure("warn", background=ui.WARN_BG, foreground=ui.WARN_FG)

    ticket = reviewed.ticket if reviewed else None
    review_lines = []
    if reviewed:
        review_lines.append(ReviewRow(f"接続先　{reviewed.title}", "heading"))
    if ticket:
        if batch:
            count = len(ticket.ordered_op_ids)
            omitted = len(ticket.selection.proposal.ordered_op_ids) - count
            review_lines.append(ReviewRow(f"選択 {count} 操作　未選択 {omitted} 操作"))
            review_lines.append(ticket.render_model[0])
            review_lines.extend(ticket.render_model[2:])
        else:
            review_lines.extend(ticket.render_model)
    else:
        summary = describe(plan, batch, reviewed.previous, reviewed.removed) if batch else plan.summary()
        review_lines.extend(ReviewRow(line) for line in summary.splitlines())
    pager = ttk.Frame(frame)
    pager.pack(fill="x", pady=(8, 0))
    query = tk.StringVar(root)
    ttk.Label(pager, text="変更内容を検索").pack(side="left")
    search = ttk.Entry(pager, textvariable=query, width=16)
    issues_only = tk.BooleanVar(root)
    search.pack(side="left", padx=(6, 10))
    page_label = ttk.Label(pager, style="Status.TLabel")
    page_index = [0]
    debounce = [None]

    def render_page():
        lines = [row for row in review_lines if row.tag in ("danger", "warn")] if issues_only.get() else review_lines
        shown, start, total, pages, current_page = review_page(lines, query.get(), page_index[0])
        page_index[0] = current_page
        details.configure(state="normal")
        details.delete("1.0", "end")
        operation = None
        for row in shown:
            if row.operation and row.operation != operation and row.text != row.operation:
                details.insert("end", row.operation + "　", "heading")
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
        if debounce[0] is not None:
            root.after_cancel(debounce[0])
        page_index[0] = 0
        debounce[0] = root.after(180, render_page)

    def move_page(delta):
        page_index[0] += delta
        render_page()

    if ticket and ticket.warnings:
        ttk.Checkbutton(pager, text="注意のみ", variable=issues_only,
                        command=schedule_render).pack(side="left")
    query.trace_add("write", schedule_render)
    root.bind("<Control-f>", lambda _: search.focus_set())
    following = ttk.Button(pager, text="次へ", command=lambda: move_page(1), style="Plain.TButton")
    following.pack(side="right")
    previous = ttk.Button(pager, text="前へ", command=lambda: move_page(-1), style="Plain.TButton")
    previous.pack(side="right", padx=(0, 6))
    page_label.pack(side="left", expand=True, anchor="w")
    render_page()

    def close_review():
        if session and batch and not batch.requests:
            session.no_change = True
        if shell:
            shell.finish(result)
        else:
            root.destroy()

    close = ttk.Button(footer, text="今回は見送る" if session and (not batch or batch.requests) else "閉じる",
                       command=close_review)
    close.pack(side="left")
    result = 1 if reviewed else 0
    submitting = [False]
    pending = None

    def back():
        nonlocal result
        if debounce[0] is not None:
            root.after_cancel(debounce[0])
        root.unbind("<Control-f>")
        result = None
        if shell:
            shell.finish(None)
        else:
            root.destroy()

    if can_return:
        back_button = ttk.Button(footer, text="選択に戻る", command=back)
        back_button.pack(side="left", padx=8)

    def submit():
        nonlocal pending
        if submitting[0]:
            return
        if batch and (batch.deletions or batch.formulas or batch.rich):
            from tkinter import messagebox
            warning = []
            if batch.deletions:
                warning.append("次の削除・消去を実行します．")
                warning.extend(batch.deletions[:8])
                if len(batch.deletions) > 8:
                    warning.append(f"ほか {len(batch.deletions)-8} 件")
            if batch.rich:
                warning.append(f"変更する {len(batch.rich)} セルで部分書式・リンク・スマートチップが失われる可能性があります．")
            if batch.formulas:
                warning.append("数式により外部への通信やデータの参照が発生する場合があります．")
            if not messagebox.askyesno("変更の最終確認", "\n".join(warning + ["確認した変更を適用しますか？"]),
                                       parent=root, default="no", icon="warning"):
                return
        if session:
            session.freeze()
        submitting[0] = True
        create.destroy()
        if can_return:
            back_button.destroy()
        close.configure(state="disabled", text="閉じる")
        status.configure(text="適用中です．このままお待ちください．")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        # Finalize cycles from earlier Tk reviews on their owning thread before
        # the executor can trigger cyclic collection while preparing the request.
        gc.collect()
        pending = pool.submit(apply_once, http, plan, reviewed,
                              before_send=session.before_send if session else None,
                              on_approval=session.on_approval if session else None)
        root.after(50, finish)

    def settle():
        """Consume a worker result exactly once, before touching any result widgets."""
        nonlocal result, pending
        future, pending = pending, None
        try:
            gid = future.result()
        except ReviewError as exc:
            if session and not session.submitted:
                session.error, session.reason = str(exc), exc.reason
            return str(exc)
        except SendRejected as exc:
            if session:
                session.rejected = exc
            return str(exc)
        except Exception as exc:
            access.record_error(exc)
            if session:
                session.reason = results.reason_for(exc)
                if not session.submitted:
                    session.error = UNSENT
                    return UNSENT
            result = 3
            return "適用結果を確認できません．再送せず対象ファイルと履歴を確認してください．"
        result = 0
        if session:
            try:
                session.applied(gid)
            except Exception as exc:
                access.record_error(exc)
                session.reason = results.reason_for(exc)
                result = 3
                return "変更は適用済みです．履歴と許可の保存状態を確認してください．"
            if session.grant_result == "conflict":
                return "変更は適用済みです．許可の更新が競合しました．今回の変更を再送せず，管理画面で許可を確認してください．"
            if session.grant_result == "failed":
                return "変更は適用済みです．許可を保存できませんでした．今回の変更を再送せず，管理画面で許可を確認してください．"
        return "変更を適用しました．シートを開いて結果を確認してください．"

    def finish():
        if not pending.done():
            root.after(50, finish)
            return
        submitting[0] = False
        message = settle()
        status.configure(text=message)
        root.protocol("WM_DELETE_WINDOW", shell._cancel if shell else root.destroy)
        close.configure(state="normal", text="閉じる")
        if shell:
            shell.finish(result)

    if reviewed and (not batch or batch.requests):
        create = ttk.Button(footer, text="確認して適用" if batch else "確認してタブを追加",
                            style="Primary.TButton", command=submit)
        create.pack(side="right")
    if shell:
        shell._cancel = lambda: None if submitting[0] else close_review()
    else:
        root.bind("<Escape>", lambda _e: None if submitting[0] else root.destroy())
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            if shell:
                shell.wait()
            elif session:
                root.wait_window(root)
            else:
                root.mainloop()
    finally:
        if pending is not None:
            # A Tk callback may have terminated the loop while work was in flight.
            # The executor has joined; preserve the result even with no window left.
            settle()
    return result


def writer():
    from spsheet_core import google
    return google.writer()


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
                     "受信プロセスと同じフォルダで，受信方式の設定がない端末から spsheet-write retry を実行します．")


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
            outcome = engine.process(store, proposal, writer, require_review=require_review,
                                     project=project, retry=retry,
                                     new_append_after=new_append_after)
        message = f"実行結果　{outcome}"
        if outcome.reason:
            message += f"　理由: {results.REASONS[outcome.reason]}"
        if outcome.unselected_count and outcome.effect in ("applied", "exported"):
            message += f"　選択 {outcome.selected_count} 件，未選択 {outcome.unselected_count} 件"
        if outcome.grant_result in ("failed", "conflict"):
            message += "　今後の許可は保存されていません．今回の操作は再送しないでください．"
        if outcome.stage:
            message += f"　段階: {results.STAGES[outcome.stage]}"
        code = results.finish(outcome)
        report(message)
        return code

    return access.run(execute, store_class=engine.Store, report=report)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if results.json_requested(argv):
        return results.run_json("write", lambda: _main(argv))
    return _main(argv)


def _main(argv):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-write", description="スプレッドシートの変更を提案・確認・適用します．")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="オフラインで変更案を保存", allow_abbrev=False)
    plan.add_argument("--result-format", choices=("json",), help="機械可読の結果を1行で表示")
    projects.add_project_option(plan)
    delivery = plan.add_mutually_exclusive_group()
    delivery.add_argument("--send", action="store_true", help="許可設定に従って変更案を実行する")
    delivery.add_argument("--send-for-review", action="store_true", help="許可済みでも今回の確認を求めて実行する")
    plan.add_argument("--changes", help="汎用変更案のJSONファイル")
    pivot = plan.add_argument_group("ピボットテーブルの簡易作成（--changes を使わない場合）")
    pivot.add_argument("--id", dest="spreadsheet_id", help="対象スプレッドシートのID")
    pivot.add_argument("--source-id", type=int, help="元タブの数値ID")
    pivot.add_argument("--source", help="元タブの名前")
    pivot.add_argument("--range", dest="area", help="見出しを含む範囲（例 B1:F）")
    pivot.add_argument("--title", help="追加するタブの名前")
    pivot.add_argument("--purpose", help="作成目的")
    pivot.add_argument("--group", dest="groups", action="append", help="分類する列（複数可）")
    pivot.add_argument("--metric", dest="metrics", action="append", nargs=3,
                      metavar=("集計方法", "列", "表示名"), help=" / ".join(FUNCTIONS))
    plan.add_argument("-o", "--output", required=True,
                      help="保存する提案ファイル名（既存ファイルは上書きしない）")
    commands.add_parser("review", help="提案だけをオフラインで確認").add_argument(
        "file", type=Path, help="提案ファイル")
    commands.add_parser("apply", help="人が接続先と提案を確認して適用").add_argument(
        "file", type=Path, nargs="?", help="提案ファイル．省略時は画面で選ぶ")
    retry_parser = commands.add_parser("retry", help="適用前停止の再確認，または人による追記の再入力")
    retry_parser.add_argument("file", type=Path, help="前回と同じ提案ファイル")
    retry_parser.add_argument("--new-append", action="store_true",
                              help="指定した適用済み追記と同じ内容を新しい業務機会として人が再入力する")
    retry_parser.add_argument("--after-attempt", help="直前の適用済み追記の試行ID（--new-appendと併用）")
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    try:
        if command == "plan":
            args.pop("result_format")
            path = args.pop("output")
            require_review = args.pop("send_for_review")
            sending = args.pop("send") or require_review
            source = args.pop("changes")
            project = args.pop("project")
            if project:
                path = projects.json_path(project, "changes", path)
                if source:
                    source = projects.json_path(project, "changes", source)
            else:
                path = Path(path)
                if source:
                    source = Path(source)
            if source:
                if any(v is not None for v in args.values()):
                    parser.error("--changes とピボットテーブルの引数は併用できません．")
                proposal = load_plan(source)
                if isinstance(proposal, GasPlan):
                    if not project:
                        parser.error("GASの変更案には --project が必要です．")
                    try:
                        proposal = gas.with_base(project, proposal)
                    except ReviewError as exc:
                        if results.request_ref.get() is None:
                            raise
                        return results.finish(results.Outcome("invalid", reason=exc.reason, stage="prepare",
                                                              proposed_count=len(proposal.edits)))
                elif not isinstance(proposal, ChangePlan):
                    parser.error("changes または edits を含む変更案を指定してください．")
            else:
                if any(v is None for v in args.values()):
                    parser.error("--changes またはピボットテーブルの全項目が必要です．")
                args["groups"] = tuple(args["groups"])
                args["metrics"] = tuple(map(tuple, args["metrics"]))
                proposal = Plan(**args)
            proposal.save(path)
            if isinstance(proposal, Plan):
                print(proposal.summary())
            elif isinstance(proposal, GasPlan):
                names = "・".join(dict.fromkeys(edit["file"] for edit in proposal.edits))
                print(f"GASの変更案 {len(proposal.edits)} 件（{names}）")
            else:
                count = sum(destructive(item) for item in proposal.changes)
                print(f"変更案 {len(proposal.changes)} 件（削除・消去を含む操作 {count} 件）")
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
        new_append = args["new_append"]
        prior_attempt = args["after_attempt"]
        if new_append != (prior_attempt is not None):
            parser.error("--new-append と --after-attempt は同時に指定してください．")
        if new_append:
            if isinstance(proposal, GasPlan) or not isinstance(proposal, ChangePlan):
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
