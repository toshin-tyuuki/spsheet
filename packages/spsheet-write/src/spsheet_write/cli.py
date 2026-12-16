"""Offline planning and preview, checked execution and manual application."""
import argparse
import gc
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys

from spsheet_core import access, google, outcome as results, projects
from . import gas
from .gas import GasPlan
from .plan import FUNCTIONS, Plan
from .approval import approve, issue, validate
from .changes import (ChangePlan, ReviewError, ReviewRow, Reviewed, SendRejected, approval_groups, compile_changes,
                      default_choices, destructive, load_plan, observe, selected_plan, snapshot)

UNSENT = "適用直前の照合または送信の準備に失敗しました．変更は送信していません．通信と履歴の保存先を確認してください．"


def target(http, plan, *, allocations=None, allocation=None):
    reviewed = _observe_target(http, plan, allocations)
    return reviewed._replace(ticket=issue(plan, reviewed, allocation=allocation))


def _observe_target(http, plan, allocations):
    if isinstance(plan, ChangePlan):
        return snapshot(http, plan, allocations=allocations)
    meta = observe(http, plan.spreadsheet_id)
    tabs = [sheet["properties"] for sheet in meta["sheets"]]
    if any(tab["title"].casefold() == plan.title.casefold() for tab in tabs):
        raise ReviewError("同名のタブがあります．既存タブは変更しません．", reason="target_changed")
    source = next((tab for tab in tabs if tab.get("sheetId", 0) == plan.source_id), None)
    if not source or source["title"] != plan.source or source.get("sheetType") != "GRID":
        raise ReviewError("元タブのID・名前・種類が一致しません．構造を再取得してください．", reason="target_changed")
    grid = source["gridProperties"]
    _, top, right, bottom = plan.bounds
    if (bottom or top + 1) > grid["rowCount"] or right > grid["columnCount"]:
        raise ReviewError("元タブの大きさを超えています．参照範囲を確認してください．", reason="target_changed")
    return Reviewed(meta["properties"]["title"], meta)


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
    if reviewed.ticket is None:
        raise ReviewError("承認対象の観測がありません．再レビューしてください．", reason="approval_mismatch")
    approved = approve(reviewed.ticket, approval_origin)
    if on_approval:
        on_approval(approved)
    if approved.ticket.payload == b'{"requests":[]}':
        return None
    # validate() rebuilds a ticket from this fresh observation exactly once.
    fresh = _observe_target(http, plan, dict(approved.ticket.allocations))
    gid = fresh.batch.gid if fresh.batch else approved.ticket.allocation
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


class ReviewSelection:
    """What the review screen may approve: the latest selection and only its own observation.

    Has no Tk. The screen reports each selection and each finished read; a read started for an
    older selection is never approvable, and a failed read keeps its fixed reason until the
    selection changes.
    """

    def __init__(self, plan, groups, selected):
        self.plan, self.groups = plan, groups
        self.generation = 0
        self._set(selected)

    def _set(self, selected):
        self.selected = tuple(selected)
        self.reviewed = self.problem = self.reason = None
        if self.groups and not any(self.selected):
            self.chosen = None
        elif all(self.selected):
            self.chosen = self.plan
        else:
            self.chosen = selected_plan(self.plan, self.groups, list(self.selected))

    def select(self, selected):
        self.generation += 1
        self._set(selected)
        return self.generation

    def observed(self, generation, reviewed=None, error=None):
        """Record a finished read. False if a later selection replaced it."""
        if generation != self.generation or self.chosen is None:
            return False
        if error is None:
            self.reviewed = reviewed
        elif isinstance(error, ReviewError):
            self.problem, self.reason = str(error), error.reason
        else:
            self.reason = results.reason_for(error)
            self.problem = results.REASONS[self.reason]
        return True

    def waiting(self):
        return self.chosen is not None and self.reviewed is None and self.problem is None

    def approvable(self):
        """(plan, observation) the person sees, or None while nothing valid is on screen."""
        if self.reviewed is None or self.problem is not None:
            return None
        return self.chosen, self.reviewed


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


def review_details(plan, http=None, *, shell, session=None, project=None):
    """One screen: choose groups, see their current values, approve exactly what is shown.

    Only selected groups are read. A deletion the person leaves out is never observed, so its
    extra fields or permissions cannot block the rest. Each selection change reads again, and
    the approval and the future-permission choices bind to the observation on screen.
    """
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    root = shell.root
    groups = approval_groups(plan) if isinstance(plan, ChangePlan) and http is not None else []
    defaults = default_choices(plan, groups)
    dangers = [not on for on in defaults]
    choosable = len(groups) > 1 or any(dangers)
    picks = [tk.BooleanVar(root, value=on) for on in defaults]
    op_ids = getattr(plan, "_op_ids", range(len(plan.changes))) if groups else ()
    drafts = compile_changes(plan).lines if choosable else []
    current = ReviewSelection(plan, groups, defaults)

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

    frame, footer = shell.screen("変更内容の確認  |  spsheet", 1000 if choosable else 900, 700,
                                 min_width=720 if choosable else 660, min_height=480)
    perm_host = ttk.Frame(frame)
    perm_host.pack(side="bottom", fill="x")

    status = ttk.Label(frame, wraplength=820)
    status.pack(side="bottom", anchor="w", pady=(6, 8))
    ui.wrap_to(status, frame)

    ttk.Label(frame, text="変更内容を確認" if http is not None else "提案のプレビュー（未接続）",
              style="Title.TLabel").pack(anchor="w")
    target_label(frame, plan, project)
    warn_banner = ttk.Frame(frame, padding=(10, 6))
    warning_label = ttk.Label(warn_banner, wraplength=820)
    warning_label.pack(anchor="w")
    ui.wrap_to(warning_label, warn_banner, 24)
    warn_anchor = ttk.Frame(frame)
    warn_anchor.pack(fill="x")

    body = ttk.Frame(frame)
    body.pack(side="top", fill="both", expand=True, pady=(10, 4))
    controls = []
    if choosable:
        picker = ttk.Frame(body)
        picker.pack(side="left", fill="y", padx=(0, 10))
        summary = ttk.Label(picker, style="Strong.TLabel")
        summary.pack(anchor="w")
        bulk = ttk.Frame(picker)
        bulk.pack(fill="x", pady=(4, 6))
        for text, mode in (("すべて", "all"), ("削除・消去を除く", "safe"), ("解除", "none")):
            button = ttk.Button(bulk, text=text, style="Plain.TButton", command=lambda m=mode: set_all(m))
            button.pack(side="left", padx=(0, 4))
            controls.append(button)
        cards = ui.ScrollableFrame(picker)
        cards.canvas.configure(width=260)
        cards.pack(fill="both", expand=True)
        for index, (group, var, danger) in enumerate(zip(groups, picks, dangers)):
            names = list(dict.fromkeys(plan.changes[i]["sheet"] for i in group))
            labels = list(dict.fromkeys(plan.changes[i]["group"] for i in group if "group" in plan.changes[i]))
            caption = "・".join(labels + names)
            caption = (caption[:31] + "…" if len(caption) > 32 else caption) + f"（{len(group)}）"
            # One hit target: the name toggles the group and shows its rows.
            box = ttk.Checkbutton(cards.inner, variable=var, text=("【削除・消去】" if danger else "") + caption,
                                  command=lambda k=index: (changed(), jump(k)),
                                  style="Danger.TCheckbutton" if danger else "TCheckbutton")
            box.pack(anchor="w", fill="x", pady=2)
            controls.append(box)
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
    details.tag_configure("excluded", foreground=ui.MUTED)

    review_lines = []
    pager = ttk.Frame(frame)
    pager.pack(fill="x", pady=(8, 0))
    query = tk.StringVar(root)
    ttk.Label(pager, text="変更内容を検索").pack(side="left")
    search = ttk.Entry(pager, textvariable=query, width=16)
    issues_only = tk.BooleanVar(root)
    search.pack(side="left", padx=(6, 10))
    page_label = ttk.Label(pager, style="Status.TLabel")
    page_index = 0
    debounce = reading = pending = None

    def options():
        """Future-permission choices for the plan and observation now on screen, never an older one."""
        if not session:
            return
        for child in perm_host.winfo_children():
            child.destroy()
        session.collect = None
        shown = current.approvable()
        if shown:
            session.options(perm_host, *shown)

    def rebuild():
        """Selected groups from their observation, the rest from the proposal alone."""
        reviewed = current.reviewed
        review_lines.clear()
        if reviewed and reviewed.ticket:
            review_lines.append(ReviewRow(f"接続先　{reviewed.title}", "heading"))
            model = reviewed.ticket.render_model
            review_lines.extend((model[0], *model[2:]) if reviewed.batch else model)
        elif http is None:
            review_lines.extend(ReviewRow(line) for line in plan.summary().splitlines())
        else:
            review_lines.append(ReviewRow(f"目的　{plan.purpose}", "heading"))
        left_out = [i for group, on in zip(groups, current.selected) if not on for i in group]
        if left_out:
            review_lines.append(ReviewRow("未選択の変更（選択すると現在の値を取得して表示します）", "heading"))
            for i in left_out:
                operation, *extra = drafts[i].split("\n")
                review_lines.append(ReviewRow(operation, "excluded", operation, op_ids[i], "operation"))
                review_lines.extend(ReviewRow(text, "excluded", operation, op_ids[i], "detail") for text in extra)

    def refresh():
        reviewed = current.reviewed
        batch = reviewed.batch if reviewed else None
        ticket = reviewed.ticket if reviewed else None
        shown = current.approvable()
        if choosable:
            count = sum(len(g) for g, on in zip(groups, current.selected) if on)
            summary.configure(text=f"選択 {count} / {len(plan.changes)} 操作")
        warn_banner.pack_forget()
        if shown and ticket and ticket.warnings:
            risks = {
                "deletion_or_clear": f"削除・消去 {len(batch.deletions)} 件",
                "existing_value_overwrite": f"既存値の上書き {batch.overwrites} セル",
                "formula": "数式の入力あり",
                "rich_text_loss": f"部分書式喪失の可能性 {len(batch.rich)} セル",
            }
            danger = "deletion_or_clear" in ticket.warnings
            warn_banner.configure(style="Danger.TFrame" if danger else "Warn.TFrame")
            warning_label.configure(text="確認が必要な内容　" + "　／　".join(risks[k] for k in ticket.warnings),
                                    style="DangerStrong.TLabel" if danger else "WarnStrong.TLabel")
            warn_banner.pack(fill="x", pady=(8, 0), after=warn_anchor)
        if pending is not None:
            return
        if current.problem:
            notice = "選択した変更を確認できません　" + current.problem + "　選択を見直してください．"
        elif current.waiting():
            notice = "選択に合わせて現在の値を取得しています…"
        elif not isinstance(plan, ChangePlan):
            notice = ("新しいタブにピボットテーブルを作成します．既存タブは変更しません．\n"
                      "分類に使う列の値と集計結果は，このファイルの閲覧者にも表示されます．")
        elif http is None:
            notice = "提案のみを表示しています．変更前のセルは適用画面で確認できます．"
        elif ticket is None:
            notice = "適用する変更を選んでください．削除・消去は必要な場合だけ選びます．"
        elif not batch.requests:
            notice = "入力内容が現在の値と同じです．変更はありません．"
        else:
            notice = "選択した変更をまとめて適用します．適用した内容は，このファイルを共有しているほかの人にも表示されます．"
        status.configure(text=notice)
        no_change = batch is not None and not batch.requests
        close.configure(text="今回は見送る" if session and not no_change else "閉じる")
        if create is not None:
            removal = batch is not None and bool(batch.deletions)
            label = "確認してタブを追加" if not isinstance(plan, ChangePlan) else (
                "削除・消去を含めて適用" if removal else "確認して適用")
            if choosable and ticket is not None:
                label += f"（{len(ticket.ordered_op_ids)} 操作）"
            create.configure(text=label, style="Danger.TButton" if removal else "Primary.TButton",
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
        nonlocal debounce, page_index
        if debounce is not None:
            root.after_cancel(debounce)
        page_index = 0
        debounce = root.after(180, render_page)

    def move_page(delta):
        nonlocal page_index
        page_index += delta
        render_page()

    def jump(index):
        nonlocal page_index
        ids = {op_ids[i] for i in groups[index]}
        position = next((n for n, row in enumerate(review_lines) if row.op_id in ids), 0)
        query.set("")
        issues_only.set(False)
        page_index = position // 100
        render_page()
        details.see(f"{position % 100 + 1}.0")

    def set_all(mode):
        for var, danger in zip(picks, dangers):
            var.set(mode == "all" or (mode == "safe" and not danger))
        changed()

    def show():
        options()
        rebuild()
        refresh()
        render_page()

    def changed():
        current.select(selection())
        if reading is None and current.chosen is not None:
            read_latest()
        show()

    def read_latest():
        # One read runs at a time. Selections made meanwhile collapse into the latest one,
        # which starts when the running read ends; closing waits for at most that one read.
        nonlocal reading
        reading = pool.submit(target, http, current.chosen)
        root.after(50, finished, reading, current.generation)

    def finished(future, generation):
        nonlocal reading
        if not future.done():
            root.after(50, finished, future, generation)
            return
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
    following = ttk.Button(pager, text="次へ", command=lambda: move_page(1), style="Plain.TButton")
    following.pack(side="right")
    previous = ttk.Button(pager, text="前へ", command=lambda: move_page(-1), style="Plain.TButton")
    previous.pack(side="right", padx=(0, 6))
    page_label.pack(side="left", expand=True, anchor="w")

    def close_review():
        reviewed = current.reviewed
        if session and current.problem:
            # Closing on a selection that could not be read is a stop with its reason, not a decline.
            session.error, session.reason, session.stage = current.problem, current.reason, "prepare"
        elif session and reviewed and reviewed.batch and not reviewed.batch.requests:
            session.no_change = True
        shell.finish(result)

    close = ttk.Button(footer, text="今回は見送る" if session else "閉じる", command=close_review)
    close.pack(side="left")
    result = 1 if http is not None else 0

    def submit():
        nonlocal pending, create
        shown = current.approvable()
        if pending is not None or reading is not None or shown is None:
            return
        chosen, reviewed = shown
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
        message = settle()
        status.configure(text=message)
        root.protocol("WM_DELETE_WINDOW", shell._cancel)
        close.configure(state="normal", text="閉じる")
        shell.finish(result)

    create = None
    if http is not None:
        create = ttk.Button(footer, style="Primary.TButton", command=submit)
        create.pack(side="right")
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
            outcome = engine.process(store, proposal, google.writer, require_review=require_review,
                                     project=project, retry=retry,
                                     new_append_after=new_append_after)
        message = f"実行結果　{outcome}"
        if outcome.reason:
            message += f"　理由: {results.REASONS[outcome.reason]}"
        if outcome.unselected_count and outcome.effect in ("applied", "exported"):
            message += f"　選択 {outcome.selected_count} 件，未選択 {outcome.unselected_count} 件"
        if outcome.applied_ops:
            message += "　適用した原案番号 " + ", ".join(map(str, outcome.applied_ops))
        if outcome.grant_result in ("failed", "conflict"):
            message += "　今後の許可は保存されていません．今回の操作は再送しないでください．"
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
        ("--source-id", "--source-id には元タブの数値ID（整数）を指定してください．"),
        ("--metric", "--metric は 集計方法・列・表示名 の3項目で指定してください．"),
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
    plan.description = "--changes またはピボットテーブルの全8項目のいずれかと，-o が必須です．GASの変更案には --project も必要です．"
    plan.add_argument("--changes", help="汎用またはGASの変更案JSON．既存タブは sheet_id:番号 で固定範囲を指定可能．照合専用範囲は checks")
    pivot = plan.add_argument_group("ピボットテーブルの簡易作成（全項目必須，--changes と併用不可）")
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
                              help="--after-attempt と併用し，指定した適用済み追記と同じ内容を人が再入力する")
    retry_parser.add_argument("--after-attempt", help="直前の適用済み追記の試行ID（--new-appendと併用）")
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
                    if source:
                        source = projects.json_path(project, "changes", source)
                else:
                    path = Path(path)
                    if source:
                        source = Path(source)
            except ValueError as exc:
                return plan_invalid(str(exc), "--project またはファイル名（--changes / -o）の指定を確認してください．")
            if source:
                if any(v is not None for v in args.values()):
                    return plan_invalid("--changes とピボットテーブルの引数は併用できません．",
                                        "--changes とピボットテーブルの引数は併用できません．")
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
                        hint = ("受信方式でGAS変更案を作成するには，--verify で得た public_artifact_ref.sha256 "
                                "を下書きの manifest に指定してください．"
                                if exc.reason == "write_arguments_invalid" else None)
                        return results.finish(results.Outcome("invalid", reason=exc.reason, stage="prepare",
                                                              proposed_count=len(proposal.edits), hint=hint))
                elif not isinstance(proposal, ChangePlan):
                    return plan_invalid("changes または edits を含む変更案を指定してください．",
                                        "--changes には changes または edits を含む下書きJSONを指定してください．")
            else:
                if any(v is None for v in args.values()):
                    return plan_invalid("--changes またはピボットテーブルの全項目が必要です．",
                                        "--changes またはピボットテーブルの全8項目（--id，--source-id，--source，"
                                        "--range，--title，--purpose，--group，--metric）を指定してください．")
                args["groups"] = tuple(args["groups"])
                args["metrics"] = tuple(map(tuple, args["metrics"]))
                try:
                    proposal = Plan(**args)
                except ValueError as exc:
                    return plan_invalid(str(exc),
                                        "ピボットテーブルの引数（--id，--source-id，--source，--range，"
                                        "--title，--purpose，--group，--metric）を確認してください．")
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
