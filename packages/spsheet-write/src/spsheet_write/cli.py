"""Offline planning and preview, checked execution and manual application."""
import argparse
import gc
import re
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
import sys
import sqlite3

from spsheet_core import access, google, outcome as results, projects
from . import gas, undo_flow
from .approval import backup_sources
from .gas import GasPlan
from .changes import (ChangePlan, ReviewError, ReviewRow, approval_groups, default_choices,
                      destructive, load_plan, merge_loss_indices)
from .sheet_review import ReviewSelection, apply_once, settle_review, target


def target_text(plan, project, title=None, connected=True):
    """Which spreadsheet the ID points at: a same-named tab in another book must be told apart."""
    label = f"案件　{project}\n" if project else ""
    name = (title if title is not None else "（取得後に表示）" if connected
            else "（未接続）")
    return label + f"スプレッドシート　{name}　対象ID　{plan.spreadsheet_id}"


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


def group_reason(plan, current, group, analyses=None):
    """Short explanation of why *group*'s operations are applied together, matching approval_groups."""
    if len(group) < 2:
        return ""
    changes = plan.changes
    pivot_sources = {item["source"] for item in changes if item["op"] in ("pivot", "pivotUpdate")}
    sheet_owners, label_owners, range_owners = {}, {}, {}
    pivot_links = set()
    for i in group:
        item = changes[i]
        if "group" not in item or item["sheet"] not in plan.tabs or item["sheet"] in pivot_sources:
            sheet_owners.setdefault(item["sheet"], set()).add(i)
        if item["op"] in ("pivot", "pivotUpdate"):
            sheet_owners.setdefault(item["source"], set()).add(i)
            pivot_links.add(item["source"])
        if "group" in item:
            label_owners.setdefault(item["group"], set()).add(i)
        if item["op"] in ("redefine", "unname"):
            range_owners.setdefault(item["id"], set()).add(i)

    reasons = []
    for name, members in sheet_owners.items():
        if len(members) < 2:
            continue
        title = current.tab_title(name)
        if name in pivot_links:
            reasons.append(f"ピボットと元データ（{title}）の関連のため")
        elif name not in plan.tabs:
            reasons.append(f"新しいタブ（{name}）と関連操作のため")
        else:
            reasons.append(f"同じタブ（{title}）の操作のため")
    for label, members in label_owners.items():
        if len(members) >= 2:
            reasons.append(f"同じグループ（{label}）のため")
    if any(len(members) >= 2 for members in range_owners.values()):
        reasons.append("同じ名前付き範囲の操作のため")

    definitions = [(i, changes[i]) for i in group
                   if changes[i]["op"] in ("add", "duplicate", "rename", "name", "redefine")]
    if definitions:
        from spsheet_get.formula import normalized_name, roles
        from .changes import analyzed_expressions

        refs = {}
        cache = {} if analyses is None else analyses
        for index, item in definitions:
            kind = "sheet" if item["op"] in ("add", "duplicate", "rename") else "name"
            target_name = item.get("title", item["sheet"]) if kind == "sheet" else item["name"]
            refs.setdefault((kind, normalized_name(target_name)), set()).add(index)
        direct_ref = uncertain_ref = False
        for i in group:
            for _expression, analysis in analyzed_expressions(changes[i], cache):
                uncertain = bool(analysis.warnings)
                for token, role, key in roles(analysis):
                    if role in ("function", "unknown") or token.upper() in ("INDIRECT", "OFFSET"):
                        uncertain = True
                    if token.type in ("COL", "COL_START") and role != "variable":
                        role, key = "name", str(token)
                    if role in ("name", "sheet"):
                        targets = refs.get((role, normalized_name(key)), ())
                        if any(index != i for index in targets):
                            direct_ref = True
                if uncertain and any(index != i for index, _ in definitions):
                    uncertain_ref = True
        if direct_ref:
            reasons.append("数式が変更対象のタブ・名前付き範囲を参照するため")
        if uncertain_ref:
            reasons.append("参照先を確定できない数式と定義変更を含むため")

    if not reasons:
        reasons.append("依存関係があるため")
    return "一緒に適用する理由：" + "／".join(dict.fromkeys(reasons)) + "．\n選択・却下もこの単位で扱います．"


def warning_banner(ticket, batch):
    risks = {
        "deletion_or_clear": f"削除・消去 {len(batch.deletions)} 件",
        "existing_value_overwrite": f"既存値の上書き {batch.overwrites} セル",
        "formula": "数式の入力あり",
        "rich_text_loss": f"部分書式が失われる可能性 {len(batch.rich)} セル",
    }
    danger = "deletion_or_clear" in ticket.warnings
    return danger, "注意　" + "／".join(risks[k] for k in ticket.warnings)


def review_notice(current, http, batch, ticket):
    if current.problem:
        return "確認できません：" + current.problem + "　選択を見直してください．"
    if http is None:
        return "プレビューのみ（変更前の値は未取得）．"
    if current.waiting():
        return "現在の値を取得中…"
    if ticket is None:
        return "適用する変更を選んでください．"
    if not batch.requests:
        return "現在の値と同じです．変更はありません．"
    return "選択した変更を適用します．適用内容は共有相手にも見えます．"


def backup_available(current, backup_banned):
    return not backup_banned and bool(current.chosen) and bool(backup_sources(current.chosen))


def execute_button_text(ticket, selected_count=None):
    apply = f"{selected_count} 件を適用" if selected_count else "適用する"
    return f"バックアップ {len(ticket.backups)} 枚と {apply}" if ticket and ticket.backups else apply


def reject_targets(groups, selected, rejected_groups, indices=None):
    """Groups one reject action applies to; empty means it must do nothing.

    Without *indices* (the bottom button) only selected groups apply; a row
    button names its one group. Already rejected groups are excluded, and
    each target is a whole approval group, so linked changes stay together.
    """
    if indices is None:
        wanted = {index for index, on in enumerate(selected) if on}
    else:
        wanted = set(indices)
    rejected = set(rejected_groups)
    return tuple(index for index in sorted(wanted)
                 if 0 <= index < len(groups) and index not in rejected)


def denied_op_numbers(groups, rejected_groups, op_ids):
    """Original operation numbers vetoed with their whole groups."""
    return sorted(int(op_ids[i]) + 1 for k in rejected_groups for i in groups[k])


def reject_closes_screen(group_count, rejected_groups, targets):
    """Whether rejecting *targets* moves this action onto the closing path.

    The last remaining group(s) close the screen straight after recording,
    bypassing the decline/Esc close paths, so callers must route unsaved
    input through the same discard confirmation before recording.
    """
    if not group_count:
        return False
    return len(set(rejected_groups) | set(targets)) >= group_count


def reject_confirmation_text(captions, *, discards_input=False):
    """What rejecting *captions* will do, shown before anything is recorded."""
    listing = "\n".join(f"・{caption}" for caption in captions)
    text = (f"次の変更 {len(captions)} 件を却下します．\n{listing}\n"
            "同じ変更案を再送しても適用されません．"
            "解除は管理画面「このファイルの却下」から行います．")
    if discards_input:
        text += ("\n画面を閉じるため，選択や設定は保存されずに失われます．"
                 "AIへのメッセージは記録されます．")
    return text


def perm_discard_text(*, veto_recorded=False):
    """Discard confirmation for a future-permission choice that was never saved."""
    if veto_recorded:
        return ("却下は記録されます．選択した次回以降の設定は保存されずに失われます．破棄して閉じますか？\n"
                "キャンセルすると画面に戻り，却下は記録されません．")
    return ("選択した次回以降の設定は保存されずに閉じます．破棄して閉じますか？\n"
            "キャンセルすると画面に戻ります．")


def page_label_text(*, filtering, total, selected_count, first, last, current_page, pages):
    """Pager caption: the apply-target count first while filtered, never clipped away."""
    if filtering:
        note = f"適用対象 {selected_count} 件" if selected_count else "適用対象なし"
        return f"{note}　{total} 行 {current_page + 1}/{pages} 頁"
    return f"{first}–{last} / {total} 行　{current_page + 1}/{pages} 頁"


def permission_toggle_text(visible, summary, notice=""):
    """Toggle caption: a reset notice is shown instead of a stale choice, never as one."""
    label = "− 次回以降の設定" if visible else "＋ 次回以降の設定"
    detail = summary or notice
    return label + (f"　{detail}" if detail else "")


def close_unsaved_items(permission_summary="", feedback_texts=(), *, feedback_sent=False,
                        selection_changed=False, backup_changed=False, permit_changed=False):
    """Labels of input/selections that closing by this path would discard.

    The decline button (and a closing rejection) sends the AI message instead
    of discarding it (``feedback_sent``), so the message is excluded there;
    Esc/× discards both entered choices and messages. The backup choice, a
    duplicate-append permit and a future-permission choice count on every
    closing path.
    """
    from spsheet_core import task_shell

    return task_shell.unsaved_items(
        selection_changed=selection_changed,
        future_permission=bool(permission_summary and str(permission_summary).strip()),
        feedback_texts=feedback_texts,
        feedback_sent=feedback_sent,
        extras=tuple(item for item, on in (("バックアップの選択", backup_changed),
                                          ("同じ内容の追記の許可", permit_changed)) if on),
    )


def has_unsaved_close_input(permission_summary, feedback_texts=(), *, feedback_sent=False,
                            selection_changed=False, backup_changed=False, permit_changed=False):
    """Whether closing by this path would discard entered input or selections.

    The decline button sends the AI message instead of discarding it
    (``feedback_sent``), so the message is excluded there; Esc/× discards
    both entered choices and messages.
    """
    return bool(close_unsaved_items(
        permission_summary, feedback_texts, feedback_sent=feedback_sent,
        selection_changed=selection_changed, backup_changed=backup_changed,
        permit_changed=permit_changed))


def detail_line(row):
    """Diff line with its change number at the head, before the cell address.

    Wrapping a long formula keeps this head on its first visual line; with
    horizontal scrolling the change number and address scrolled away.
    """
    if getattr(row, "role", "") == "detail" and row.op_id is not None and row.text != row.operation:
        return f"変更 {int(row.op_id) + 1}　{row.text.lstrip()}"
    return row.text


def bulk_picks(mode, dangers, rejected_groups):
    """Checkbox values for a bulk choice (すべて/削除・消去を除く/解除).

    Rejected groups always stay off, whatever the bulk choice.
    """
    return tuple(index not in rejected_groups
                 and (mode == "all" or (mode == "safe" and not danger))
                 for index, danger in enumerate(dangers))


def first_op_row(lines, op_ids):
    """Row index of a group's first diff line, for jumping to it; 0 when absent."""
    ids = set(op_ids)
    return next((n for n, row in enumerate(lines) if row.op_id in ids), 0)


_DETAIL_MOVES = {"Down": "insert+1displayline", "Up": "insert-1displayline",
                 "Left": "insert-1c", "Right": "insert+1c",
                 "Home": "insert linestart", "End": "insert lineend"}


def details_key_action(keysym, *, ctrl=False, shift=False):
    """What the read-only details pane does with a key, without touching Tk.

    Returns "search", "next"/"prev" (focus), "move:<mark>", "page:<-1|1>",
    "pass" (let Tk handle it: Escape still reaches the window binding and
    Ctrl+C still copies), or "break" (swallow the key).
    """
    if ctrl and keysym in ("f", "F"):
        return "search"
    if keysym == "Tab":
        return "prev" if shift else "next"
    if keysym == "ISO_Left_Tab":
        return "prev"
    if keysym in _DETAIL_MOVES:
        return f"move:{_DETAIL_MOVES[keysym]}"
    if keysym in ("Prior", "Next"):
        return f"page:{-1 if keysym == 'Prior' else 1}"
    if keysym == "Escape" or (ctrl and keysym in ("c", "C")):
        return "pass"
    return "break"


def review_close_kind(problem, batch_empty):
    """How closing the Sheets review through close_review is recorded.

    A selection that could not be read is a stop with its reason, not a
    decline; a read whose batch is empty applied nothing. Rejecting the
    last group(s) never reaches this judgement: it records the veto and
    closes as 却下 even when the selection was unreadable, because the
    recorded veto, not the failed read, is then why nothing applies.
    """
    if problem:
        return "problem"
    if batch_empty:
        return "no_change"
    return "decline"


def footer_state(*, choosable, selected_count, group_count, shown, ticket, batch,
                 session_present, groups, selected, rejected_groups,
                 has_execute, has_reject, backup_ok):
    """Every label/state refresh() applies, decided from the screen state alone."""
    banner = warning_banner(ticket, batch) if shown and ticket and ticket.warnings else None
    no_change = batch is not None and not batch.requests
    targets = reject_targets(groups, selected, rejected_groups)
    return {
        "summary": f"選択 {selected_count} / {group_count} 件" if choosable else None,
        "banner": banner,
        "backup_state": "normal" if backup_ok else "disabled",
        "close_label": "今回は見送る" if session_present and not no_change else "閉じる",
        "execute_label": execute_button_text(ticket, selected_count) if has_execute else None,
        "execute_style": ("Danger.TButton" if batch is not None and bool(batch.deletions)
                          else "Primary.TButton") if has_execute else None,
        "execute_state": ("normal" if shown and (batch is None or batch.requests)
                          else "disabled") if has_execute else None,
        "reject_label": (f"選択を却下（{len(targets)} 件）" if targets
                         else "選択を却下") if has_reject else None,
        "reject_state": ("normal" if targets else "disabled") if has_reject else None,
    }


def duplicate_append_groups(plan, groups):
    """Approval-group indices that contain an append operation."""
    return tuple(index for index, group in enumerate(groups)
                 if any(plan.changes[i]["op"] == "append" for i in group))


def _compiled_positions(plan, op_ids):
    """Compiled-plan positions mapped to indices into ``plan.changes``.

    ``op_ids`` is the compiled plan's ``_op_ids`` (compiled position ->
    original change index). ``plan`` may be the original proposal (its own
    ids are the identity, so the mapping is ``op_ids`` itself) or the
    selected sub-plan itself, whose ``_op_ids`` maps its positions to
    original indices. In the latter case the original ids must be translated
    back through the sub-plan's own ids: passing them through unchanged would
    read them as positions in the sub-plan and name the group numbered by the
    original id instead of the first retained on-screen group.
    """
    if op_ids is None:
        return tuple(range(len(plan.changes)))
    plan_ids = tuple(getattr(plan, "_op_ids", range(len(plan.changes))))
    by_original = {}
    for position, original in enumerate(plan_ids):
        by_original.setdefault(original, position)
    mapped = []
    for original in op_ids:
        # An original id that is not one of ``plan``'s own operations cannot
        # be placed in ``plan``; never guess a position for it.
        mapped.append(by_original.get(original, -1))
    return tuple(mapped)


def merge_loss_groups(plan, groups, merge_losses, op_ids=None):
    """Group indices whose merge on an existing tab discards values or notes.

    ``merge_losses`` keys are 1-based numbers within the compiled (selected)
    plan; ``op_ids`` is that plan's ``_op_ids``. ``groups`` may be the
    original proposal's groups or the selected sub-plan's own groups (after
    a partial rejection the screen may be working from the sub-plan), and
    the returned indices are positions in the ``groups`` list as passed.
    """
    lost = set(merge_loss_indices(plan, merge_losses, _compiled_positions(plan, op_ids)))
    return tuple(index for index, group in enumerate(groups)
                 if any(i in lost for i in group))


def merge_loss_deselect(selected, loss_groups, explicit_groups=()):
    """Selection after a read first shows merge losses, as ``(picks, turned_off)``.

    A group whose merge would discard values or notes is turned off unless
    the person explicitly selected it (a manual toggle, a すべて bulk
    choice, or the duplicate-append permit). This only ever turns groups
    off: a group already off, a manual selection and every other group are
    left exactly as they were, so a different group is never deselected.
    """
    explicit = set(explicit_groups or ())
    turned_off = tuple(index for index in loss_groups or ()
                       if 0 <= index < len(selected) and selected[index]
                       and index not in explicit)
    off = set(turned_off)
    picks = tuple(bool(on) and index not in off for index, on in enumerate(selected))
    return picks, turned_off


def gated_picks(selected, append_groups, allow_append):
    """Selection with duplicate append groups forced off until permitted."""
    blocked = set(append_groups)
    return tuple(bool(on) and (allow_append or index not in blocked)
                 for index, on in enumerate(selected))


def append_date_text(created):
    if type(created) not in (int, float) or not created:
        return ""
    from datetime import datetime
    return datetime.fromtimestamp(created).strftime("%Y-%m-%d")


def duplicate_append_text(state, created=None):
    """Always-visible one-line duplicate-append notice for a picker row."""
    date = append_date_text(created)
    if state == "applied":
        return f"前回（{date}）と同じ内容の追記です" if date else "前回と同じ内容の追記です"
    if state == "unknown":
        return "前回と同じ内容の追記ですが，結果が不明です"
    return ""


def duplicate_append_tooltip(state, created=None, latest_attempt_id=None):
    """Detailed duplicate-append match shown only in a tooltip."""
    date = append_date_text(created)
    if state == "applied":
        text = "過去に適用済みの追記と同じ内容です．"
        if date:
            text += f"前回の適用は{date}です．"
        return (text + "もう一度追記する場合は「同じ内容をもう一度追記する」に印を付け，"
                "この追記を適用対象に選んでください．印は今回の適用だけに効きます．")
    if state == "unknown":
        text = "前回と同じ内容の追記ですが，直前の試行の結果が不明です．"
        if latest_attempt_id:
            text += f"最新の試行は{latest_attempt_id}です．"
        return (text + "先に管理画面で結果を確かめて記録してください．"
                "結果が分かるまでこの追記は適用できません．")
    return ""


def group_captions(plan, current, groups, dangers, rejected_groups,
                   duplicate_groups=(), duplicate_state=None, duplicate_created=None):
    """Picker heading texts and style kinds ("rejected"/"danger"/"normal") per group."""
    suffix = duplicate_append_text(duplicate_state, duplicate_created)
    return [(group_caption(plan, current, group, index, danger, rejected_groups)
             + (f"．{suffix}" if suffix and index in duplicate_groups else ""),
             "rejected" if index in rejected_groups else "danger" if danger else "normal")
            for index, (group, danger) in enumerate(zip(groups, dangers))]


def selection_reset_notice(summary):
    """Caption note for a future-permission choice reset by a selection change."""
    return "（選択が変わったため今回のみに戻しました）" if summary else ""


def picker_sash_minimum(sash_pos, canvas_width, checkbox_width, deny_width):
    """Smallest sash position keeping the picker usable at the details pane.

    Heading wraps at a 160px minimum, so the pane must stay wide enough for
    the checkbox, heading and per-row reject button plus the scrollbar.
    Widths measure smaller before the first layout than once settled, hence
    the allowance on top of the settled sizes.
    """
    needed_canvas = checkbox_width + deny_width + 160 + 6 + 18
    return sash_pos - canvas_width + needed_canvas


def picker_row(parent, var, *, danger, on_toggle, on_reject=None):
    """One picker row: a checkbox, its wrapping heading, optional reject button.

    The heading is the hit target: clicking it toggles the same group the
    checkbox would (ttk.Checkbutton has no wraplength). Returns
    (box, heading, deny_button_or_None); captions() sets the heading text.
    """
    from tkinter import ttk

    row = ttk.Frame(parent)
    row.pack(anchor="w", fill="x", pady=1)
    box = ttk.Checkbutton(row, variable=var, command=on_toggle,
                          style="Danger.TCheckbutton" if danger else "TCheckbutton")
    box.pack(side="left", anchor="nw")
    heading = ttk.Label(row, style="DangerStrong.TLabel" if danger else "TLabel")
    heading.pack(side="left", fill="x", expand=True, padx=(2, 4))
    heading.bind("<Button-1>", lambda _e, b=box, v=var:
                 None if b.instate(["disabled"]) else (v.set(not v.get()), on_toggle()))
    deny = None
    if on_reject is not None:
        deny = ttk.Button(row, text="却下", command=on_reject)
        deny.pack(side="right")
    return box, heading, deny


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
    from tkinter import ttk
    from spsheet_core import review_style as ui

    dialog = ui.modal_dialog(root, title="削除の影響を追加確認")
    ui.fit_window(dialog, 760, 480, min_width=560, min_height=300)
    accepted = None

    def accept():
        nonlocal accepted
        accepted = ticket
        dialog.destroy()

    outer = ttk.Frame(dialog, padding=12)
    outer.pack(fill="both", expand=True)
    _footer, buttons = ui.button_row(outer, (
        {"key": "back", "text": "戻る", "command": dialog.destroy, "pack": {"side": "left"}},
        {"key": "accept", "text": "影響を承認して適用", "style": "Danger.TButton", "command": accept,
         "pack": {"side": "right"}},
    ), side="bottom", fill="x", pady=(10, 0))
    ui.divider(outer, side="bottom", pady=(10, 0))
    ui.tooltip(buttons["accept"], "削除以外も含め，選択した変更全体を再照合して今回限り適用します．")
    warn_box = ttk.Frame(outer, style="Danger.TFrame", padding=(10, 8))
    warn_box.pack(fill="x", pady=(0, 10))
    warning = ttk.Label(
        warn_box,
        text=f"削除により次の構成物や参照範囲が変わるか，失われる可能性があります（{len(ticket.impacts)} 件）．",
        wraplength=680, style="DangerStrong.TLabel",
    )
    warning.pack(anchor="w")
    ui.wrap_to(warning, warn_box, 24)
    text_frame = ttk.Frame(outer)
    text_frame.pack(fill="both", expand=True)
    body = ui.text_box(text_frame, readonly=True, mono=True, wrap="word", scroll="y", height=12)
    body.insert("1.0", f"スプレッドシート　{title}\n対象ID　{spreadsheet_id}\n\n" + "\n\n".join(ticket.impacts))
    body.configure(state="disabled")
    body.pack(side="left", fill="both", expand=True)
    ui.activate_modal(dialog, on_escape=lambda _: dialog.destroy(), focus=buttons["back"])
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
    duplicate_state = getattr(session, "duplicate_state", None) if session else None
    if not isinstance(duplicate_state, str) or duplicate_state not in ("applied", "unknown"):
        duplicate_state = None
    duplicate_created = getattr(session, "duplicate_created", None) if session else None
    append_groups = duplicate_append_groups(plan, groups) if duplicate_state else ()
    if duplicate_state:
        # Default off: the duplicate append stays out of the selection (and
        # its picker row is disabled) until the person ticks the permit box.
        defaults = list(gated_picks(defaults, append_groups, False))
    picks = [tk.BooleanVar(root, value=on) for on in defaults]
    # Groups the person has themselves turned on (row toggle, すべて bulk
    # choice, duplicate-append permit). A merge loss first shown by a later
    # read only turns a group off when it is not in here; a default-on group
    # the person never touched is not an explicit selection.
    explicit_groups = set()
    current = ReviewSelection(plan, groups, defaults, analyses)

    def selection():
        return tuple(var.get() for var in picks)

    def deselect_first_merge_losses(reviewed, chosen_plan):
        """Turn off groups this read first shows would lose values to a merge.

        Only groups that are on, not rejected and not explicitly selected by
        the person are turned off, and they become dangers with the off
        choice as the new default (so closing does not report it as the
        person's own unsaved change). Returns the turned-off groups; the
        caller re-reads the new selection. A manual selection made after a
        loss was shown stays on, as does every other group.
        """
        nonlocal defaults
        if reviewed is None or chosen_plan is None or not groups:
            return ()
        loss_groups = merge_loss_groups(
            plan, groups, getattr(getattr(reviewed, "batch", None), "merge_losses", None),
            getattr(chosen_plan, "_op_ids", None))
        # Rejected groups are already off in ``picks``, so they cannot be
        # turned off here.
        for index in loss_groups:
            dangers[index] = True
        _picks, turned_off = merge_loss_deselect(
            selection(), loss_groups, explicit_groups)
        if not turned_off:
            return ()
        defaults = list(defaults)
        for index in turned_off:
            defaults[index] = False
            picks[index].set(False)
            explicit_groups.discard(index)
        current.select(selection())
        return turned_off

    if http is not None and current.chosen is not None:
        if session:
            session.stage = "prepare"

        def read_initial(chosen_plan, *, reuse=False):
            reviewed = session.reviewed if reuse else target(http, chosen_plan)
            if session is not None and getattr(session, "undo_prior", None):
                session.undo_check(reviewed)
            return reviewed

        try:
            chosen = current.chosen
            reuse = bool(session and session.reviewed is not None
                         and session.reviewed_plan is chosen)
            initial = read_initial(chosen, reuse=reuse)
            current.observed(current.generation, initial)
            # A merge on an existing tab that this first read shows would
            # discard values/notes starts unselected, like other deletions.
            # This runs only before the person has chosen anything: a group
            # selected by hand afterwards is respected on later reads, a
            # loss-free merge stays selected, and groups already off (a
            # duplicate-append gate or a static deletion) stay off.
            # Each fresh read is a new first look at the remaining groups:
            # keep applying the rule (and re-reading the reduced selection)
            # until a read shows no newly discovered loss.
            reviewed_now, chosen_now = initial, chosen
            while deselect_first_merge_losses(reviewed_now, chosen_now):
                choosable = len(groups) > 1 or any(dangers)
                if current.chosen is None:
                    break
                fresh = read_initial(current.chosen)
                chosen_now = current.chosen
                current.observed(current.generation, fresh)
                reviewed_now = fresh
        except Exception as exc:
            if not choosable:
                raise  # nothing to deselect: stop as before, with the engine's reason
            if not isinstance(exc, ReviewError):
                access.record_error(exc)
            current.observed(current.generation, error=exc)  # the person can deselect what failed
        if session:
            session.stage = "review"

    from spsheet_core import review_frame

    layout = shell.screen("変更内容の確認  |  spsheet", 1000 if choosable else 900, 700,
                          min_width=720 if choosable else 660, min_height=480,
                          heading="変更内容を確認" if http is not None else "提案のプレビュー（未接続）")
    frame, footer = layout.body, layout.footer
    # Toggles sit in the always-visible bar above the footer; their panels
    # use the shared frame's capped options strip, so expanding one only
    # shrinks the body within that cap and closing it leaves no strip behind.
    perm_visible = tk.BooleanVar(root, value=False)
    perm_summary = ""
    perm_notice = ""
    toggle_row = permission_panel = perm_host = perm_toggle = None
    if session is not None:
        toggle_row = ttk.Frame(layout.toggles)
        toggle_row.pack(fill="x", pady=(6, 0))
        permission_panel = ttk.Frame(layout.options)
        permission_panel.pack(fill="x")
        perm_host = ttk.Frame(permission_panel)

    def refresh_permission_caption():
        if perm_toggle is not None:
            perm_toggle.configure(text=permission_toggle_text(
                perm_visible.get(), perm_summary, perm_notice))

    def toggle_permissions():
        nonlocal perm_notice
        if perm_host is None:
            return
        # Opening or closing the panel acknowledges a one-time reset notice.
        perm_notice = ""
        if perm_visible.get():
            perm_visible.set(False)
            perm_host.pack_forget()
        else:
            perm_visible.set(True)
            perm_host.pack(fill="x", pady=(4, 0))
        refresh_permission_caption()

    def update_permission_caption(summary):
        # A fresh choice (including an explicit 今回のみ, reported as "")
        # supersedes any reset notice; the notice is never stored as a choice.
        nonlocal perm_summary, perm_notice
        perm_summary = summary
        perm_notice = ""
        refresh_permission_caption()

    if session is not None:
        perm_toggle = ttk.Button(toggle_row, text="＋ 次回以降の設定",
                                 command=toggle_permissions)
        perm_toggle.pack(side="left")
        ui.tooltip(perm_toggle, "適用成功後に保存します．選択を変えると「今回のみ」に戻ります．")

    status = ttk.Label(frame, wraplength=820, style="Status.TLabel")
    status.pack(side="bottom", anchor="w", pady=(1, 2))
    ui.wrap_to(status, frame)

    book = target_label(layout.card, plan, project, current.title, connected=http is not None)
    book.configure(style="CardStrong.TLabel")
    book.pack_configure(pady=0)
    ui.tooltip(book, "URLの /d/〜/ のIDと一致するか確認してください．同名の別ファイルと区別できます．")
    # Keep the project/title/ID card, but give its height back to the body at
    # the minimum window size: the shared frame's card padding is generous
    # for a two-line target line.
    layout.card.pack_configure(pady=(4, 6))
    layout.card.configure(padding=(12, 4))
    warn_banner = ttk.Frame(frame, padding=(10, 4), style="Warn.TFrame")
    warning_label = ttk.Label(warn_banner, wraplength=760, style="WarnStrong.TLabel")
    warning_label.pack(anchor="w")
    ui.wrap_to(warning_label, warn_banner, 24)
    warn_anchor = ttk.Frame(frame)
    warn_anchor.pack(fill="x")

    body = ttk.PanedWindow(frame, orient="horizontal")
    body.pack(side="top", fill="both", expand=True, pady=(1, 1))
    controls, boxes, deny_buttons = [], [], []
    backup = tk.BooleanVar(root)
    backup_box = backup_banned = None
    if http is not None and any(item["sheet"] in plan.tabs for item in plan.changes):
        # Display only: start_send checks the live rule again before sending.
        backup_banned = session is not None and session.store.mode(plan.spreadsheet_id, "create") == "禁止"
        backup_box = ttk.Checkbutton(warn_anchor, text="バックアップを追加（禁止中）"
                                     if backup_banned else "バックアップを追加",
                                     variable=backup, command=lambda: toggle_backup())
        backup_box.pack(anchor="w")
        ui.tooltip(backup_box, "タブの作成が禁止されているため使えません．" if backup_banned
                   else "選択した既存タブごとに変更前の非表示複製（_BACKUP_…）を作ります．この適用だけに含まれます．")
        controls.append(backup_box)
    permit_var = tk.BooleanVar(root, value=False)
    if session is not None and duplicate_state and append_groups:
        if duplicate_state == "applied":
            if not choosable:
                permit_info = ttk.Label(warn_anchor, wraplength=760, style="WarnStrong.TLabel",
                                        text=duplicate_append_text(duplicate_state, duplicate_created))
                permit_info.pack(anchor="w")
                ui.wrap_to(permit_info, warn_anchor, 24)
            permit_box = ttk.Checkbutton(warn_anchor, text="同じ内容をもう一度追記する",
                                         variable=permit_var, command=lambda: toggle_permit())
            permit_box.pack(anchor="w")
            ui.tooltip(permit_box, duplicate_append_tooltip(duplicate_state, duplicate_created))
            controls.append(permit_box)
        else:
            latest_id = None
            try:
                from .engine import append_keys
                keys = append_keys(plan)
                if keys:
                    latest = session.store.append_latest_attempt(plan.spreadsheet_id, keys[0])
                    latest_id = latest[0] if latest else None
            except Exception as exc:
                access.record_error(exc)
            permit_note = ttk.Label(
                warn_anchor, wraplength=760, style="WarnStrong.TLabel",
                text=duplicate_append_text(duplicate_state) + "．先に結果を確かめてください．")
            permit_note.pack(anchor="w")
            ui.wrap_to(permit_note, warn_anchor, 24)
            ui.tooltip(permit_note, duplicate_append_tooltip(duplicate_state, duplicate_created, latest_id))
    if session is not None and getattr(session, "undo_prior", None):
        undo_notice = ttk.Label(warn_anchor, text=undo_flow.UNDO_NOTICE,
                                wraplength=760, style="WarnStrong.TLabel", justify="left")
        undo_notice.pack(anchor="w")
        ui.wrap_to(undo_notice, warn_anchor, 24)
    rejected_groups = set()
    if choosable:
        picker = ttk.Frame(body)
        picker_head = ttk.Frame(picker)
        picker_head.pack(fill="x", pady=(0, 1))
        summary = ttk.Label(picker_head, style="Strong.TLabel")
        summary.pack(side="left")
        bulk = ttk.Frame(picker_head)
        bulk.pack(side="right")
        for text, mode in (("すべて", "all"), ("削除・消去を除く", "safe"), ("解除", "none")):
            button = ttk.Button(bulk, text=text, command=lambda m=mode: set_all(m), padding=(8, 2))
            button.pack(side="left", padx=(0, 4))
            if mode == "all":
                ui.tooltip(button, "削除・消去を含む変更もすべて選びます（却下済みは除きます）．")
            controls.append(button)
        cards = ui.ScrollableFrame(picker)
        cards.canvas.configure(width=340, height=60)
        cards.pack(fill="both", expand=True)
        for index, (group, var, danger) in enumerate(zip(groups, picks, dangers)):
            box, heading, deny = picker_row(
                cards.inner, var, danger=danger, on_toggle=lambda k=index: changed(k),
                on_reject=(lambda k=index: reject_groups([k])) if session else None)
            if len(group) > 1:
                reason_fn = lambda g=group: group_reason(plan, current, g, analyses)
                ui.tooltip(box, reason_fn)
                ui.tooltip(heading, reason_fn)
            controls.append(box)
            boxes.append((box, heading, group, danger))
            if deny is not None:
                ui.tooltip(deny, "この組の変更をまとめて却下します（管理画面で解除するまで適用されません）．"
                           if len(group) > 1 else "この変更を却下します（管理画面で解除するまで適用されません）．")
                controls.append(deny)
                deny_buttons.append(deny)
        # The sash (not a resize binding) sizes the picker; each heading's
        # wraplength follows the row width via the shared wrap_to helper,
        # reserving the checkbox and per-row reject button measured once.
        root.update_idletasks()
        margin = (boxes[0][0].winfo_reqwidth() if boxes else 0) + \
            max((w.winfo_reqwidth() for w in deny_buttons), default=0) + 10
        for _box, heading, _group, _danger in boxes:
            ui.wrap_to(heading, cards.inner, margin)
        body.add(picker, weight=0)

    def captions():
        """Group names with live tab titles, refreshed once any read has seen them."""
        styles = {"rejected": "Hint.TLabel", "danger": "DangerStrong.TLabel", "normal": "TLabel"}
        for (_box, heading, _group, _danger), (text, kind) in zip(
                boxes, group_captions(plan, current, groups, dangers, rejected_groups,
                                      duplicate_groups=append_groups,
                                      duplicate_state=duplicate_state,
                                      duplicate_created=duplicate_created)):
            heading.configure(text=text, style=styles[kind])

    def enforce_permit_gate():
        """Keep duplicate append groups unselected and disabled until permitted."""
        if not duplicate_state:
            return
        allow = duplicate_state == "applied" and permit_var.get()
        for index in append_groups:
            if not allow:
                picks[index].set(False)
            if index < len(boxes):
                boxes[index][0].configure(state="normal" if allow else "disabled")

    def toggle_permit():
        if permit_var.get():
            for index in append_groups:
                picks[index].set(True)
                explicit_groups.add(index)
        else:
            explicit_groups.difference_update(append_groups)
        enforce_permit_gate()
        changed()

    captions()
    from spsheet_core.feedback import Feedback
    feedback = Feedback(layout.options, current.feedback_labels(), toggle_parent=toggle_row) if session else None
    if perm_toggle is not None:
        controls.append(perm_toggle)
    if feedback is not None:
        controls.append(feedback.toggle)
    # One logical line per row, wrapped at the pane width: the change number
    # and cell address stay at the head of the first visual line (see
    # detail_line), instead of scrolling away with horizontal scrolling.
    # The pane rests in state="disabled" (render_page enables it only to
    # refill the text), so Tk itself rejects every edit, including paste
    # selection; this one key handler only moves focus/cursor, passes
    # copy and Escape through, and sends Ctrl+F to the search field.
    details_pane = ttk.Frame(body)
    details = ui.text_box(details_pane, readonly=True, width=48, height=12, wrap="word", scroll="y",
                          padx=10, pady=6, spacing1=2, spacing3=2, takefocus=True, state="disabled")
    details.pack(side="left", fill="both", expand=True)
    body.add(details_pane, weight=1)
    if choosable:
        # ttk.PanedWindow has no per-pane minimum, so clamp the sash
        # wherever the picker reports a move past it: the heading wraps
        # at a 160px minimum (wrap_to), so the pane must stay wide enough
        # for the checkbox, heading and per-row reject button (margin)
        # plus the cards scrollbar, or the reject button leaves the list.
        root.update_idletasks()
        with suppress(tk.TclError):
            clamp_queued = False
            picker_min_sash = None

            def picker_min():
                # Requested widths only settle once the screen is laid out,
                # which is after this runs at build time, so measure once
                # at the first idle (after the first layout) and cache it.
                nonlocal picker_min_sash
                if picker_min_sash is None:
                    picker_min_sash = picker_sash_minimum(
                        body.sashpos(0), cards.canvas.winfo_width(), boxes[0][0].winfo_reqwidth(),
                        max((button.winfo_reqwidth() for button in deny_buttons), default=0))
                return picker_min_sash

            root.after_idle(picker_min)

            def clamp_picker_sash(_event=None):
                # Setting the sash inside the picker's Configure event lands
                # in the paned window's own layout pass and does not resize
                # the panes; apply it at idle, once that pass has finished.
                nonlocal clamp_queued
                if clamp_queued:
                    return
                with suppress(tk.TclError):
                    if body.sashpos(0) >= picker_min():
                        return
                clamp_queued = True

                def apply_clamp():
                    nonlocal clamp_queued
                    clamp_queued = False
                    with suppress(tk.TclError):
                        if body.sashpos(0) < picker_min():
                            body.sashpos(0, picker_min())

                root.after_idle(apply_clamp)

            picker.bind("<Configure>", clamp_picker_sash, add="+")

    def _details_key(event):
        action = details_key_action(event.keysym, ctrl=bool(event.state & 0x4),
                                    shift=bool(event.state & 0x1))
        if action == "search":
            with suppress(tk.TclError):
                search.focus_set()
        elif action in ("next", "prev"):
            step = "tk_focusNext" if action == "next" else "tk_focusPrev"
            nxt = details.tk.call(step, str(details))
            if nxt:
                details.tk.call("focus", nxt)
        elif action.startswith("move:"):
            details.mark_set("insert", action[5:])
            details.see("insert")
        elif action.startswith("page:"):
            details.yview_scroll(int(action[5:]), "pages")
        elif action == "pass":
            return None
        return "break"

    details.bind("<KeyPress>", _details_key)
    details.tag_configure("heading", font=ui.BOLD_FONT, foreground=ui.BLUE)
    details.tag_configure("danger", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
    details.tag_configure("warn", background=ui.WARN_BG, foreground=ui.WARN_FG)
    details.tag_configure("excluded", foreground=ui.MUTED)

    review_lines = []
    pager = ttk.Frame(frame)
    # Packed ahead of the expanding body so a short window shrinks the text, not these controls.
    pager.pack(side="bottom", fill="x", pady=(1, 0), before=body)
    query = tk.StringVar(root)
    ttk.Label(pager, text="検索").pack(side="left")
    search = ttk.Entry(pager, textvariable=query, width=16)
    issues_only = tk.BooleanVar(root)
    search.pack(side="left", padx=(6, 10))
    ui.tooltip(search, "差分を検索（Ctrl+Fで移動，Escで解除）．")
    page_label = ttk.Label(pager, style="Status.TLabel", wraplength=240)
    ui.tooltip(page_label, "検索・絞り込みは表示だけを変え，選択中の変更は適用対象のままです．")
    page_index = 0
    debounce = reading = pending = focus_group = None
    # Set when this screen ends: delayed callbacks check it and drop their
    # results instead of touching widgets the next screen already replaced.
    closed = False
    poll_id = search_trace = find_id = None

    def options():
        """Future-permission choices for the plan and observation now on screen, never an older one."""
        if not session:
            return
        for child in perm_host.winfo_children():
            child.destroy()
        session.collect = None
        shown = current.approvable()
        refresh_permission_caption()
        if shown:
            session.options(perm_host, *shown, on_choice=update_permission_caption)

    def refresh():
        reviewed = current.reviewed
        batch = reviewed.batch if reviewed else None
        ticket = reviewed.ticket if reviewed else None
        shown = current.approvable()
        state = footer_state(
            choosable=choosable, selected_count=sum(1 for on in current.selected if on),
            group_count=len(groups), shown=shown is not None, ticket=ticket, batch=batch,
            session_present=bool(session), groups=groups, selected=current.selected,
            rejected_groups=rejected_groups, has_execute=create is not None,
            has_reject=reject_button is not None,
            backup_ok=backup_available(current, backup_banned) if backup_box is not None else False)
        if state["summary"] is not None:
            summary.configure(text=state["summary"])
        warn_banner.pack_forget()
        if state["banner"] is not None:
            danger, text = state["banner"]
            warn_banner.configure(style="Danger.TFrame" if danger else "Warn.TFrame")
            warning_label.configure(text=text, style="DangerStrong.TLabel" if danger else "WarnStrong.TLabel")
            warn_banner.pack(fill="x", pady=(1, 0), after=warn_anchor)
        if pending is not None:
            return
        if backup_box is not None:
            backup_box.configure(state=state["backup_state"])
        status.configure(text=review_notice(current, http, batch, ticket))
        close.configure(text=state["close_label"])
        if create is not None:
            create.configure(text=state["execute_label"])
            create.configure(style=state["execute_style"], state=state["execute_state"])
        if reject_button is not None:
            reject_button.configure(text=state["reject_label"], state=state["reject_state"])

    def render_page():
        nonlocal page_index, debounce
        if closed:
            return
        debounce = ui.cancel_after(root, debounce)
        lines = [row for row in review_lines if row.tag in ("danger", "warn")] if issues_only.get() else review_lines
        shown, start, total, pages, current_page = review_page(lines, query.get(), page_index)
        page_index = current_page
        details.configure(state="normal")
        details.delete("1.0", "end")
        operation = None
        for row in shown:
            if row.role == "detail":
                text = detail_line(row)
            else:
                if row.operation and row.operation != operation and row.text != row.operation:
                    details.insert("end", row.operation + "　", "excluded" if row.tag == "excluded" else "heading")
                text = row.text
            operation = row.operation
            details.insert("end", text + "\n", row.tag or ())
        if not shown:
            details.insert("end", "該当する差分はありません．\n")
        # Rest in Tk's disabled state: it stays focusable, scrollable and
        # copyable, but nothing can edit the text on screen.
        details.mark_set("insert", "1.0")
        details.yview_moveto(0)
        details.configure(state="disabled")
        first = start + 1 if total else 0
        last = start + len(shown)
        page_label.configure(text=page_label_text(
            filtering=bool(query.get()) or issues_only.get(), total=total,
            selected_count=sum(1 for on in current.selected if on),
            first=first, last=last, current_page=current_page, pages=pages))
        previous.configure(state="normal" if current_page else "disabled")
        following.configure(state="normal" if current_page + 1 < pages else "disabled")

    def schedule_render(*_args):
        nonlocal debounce, page_index, focus_group
        if closed:
            return
        focus_group = None
        page_index = 0
        debounce = ui.schedule_debounced(root, debounce, 180, render_page)

    def move_page(delta):
        nonlocal page_index, focus_group
        focus_group = None
        page_index += delta
        render_page()

    def jump(index):
        nonlocal page_index
        position = first_op_row(review_lines, {current.op_ids[i] for i in groups[index]})
        page_index = position // 100
        render_page()
        line = f"{position % 100 + 1}.0"
        details.mark_set("insert", line)
        details.see(line)

    def set_all(mode):
        bulk = bulk_picks(mode, dangers, rejected_groups)
        for var, on in zip(picks, bulk):
            var.set(on)
        if mode == "all":
            # すべて is an explicit choice of every (non-rejected) group,
            # dangers included.
            explicit_groups.update(index for index, on in enumerate(bulk) if on)
        elif mode == "none":
            explicit_groups.clear()
        else:
            # 削除・消去を除く keeps only groups that are not dangers: groups
            # it turns on are not marked explicit, so a loss first shown by
            # the read it triggers still turns its group off.
            explicit_groups.intersection_update(
                index for index, on in enumerate(bulk) if on)
        changed()

    def show():
        enforce_permit_gate()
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
        nonlocal focus_group, perm_summary, perm_notice
        if index is not None:
            query.set("")
            issues_only.set(False)
        # A choice belonged to the previous selection/observation: reset it
        # once, say so in the toggle caption, and drop any older notice.
        perm_notice = selection_reset_notice(perm_summary)
        perm_summary = ""
        refresh_permission_caption()
        enforce_permit_gate()
        if duplicate_state and not (duplicate_state == "applied" and permit_var.get()):
            explicit_groups.difference_update(append_groups)
        if index is not None:
            # The row the person toggled: turning it on by hand is an
            # explicit selection (respected even if the read it triggers
            # first shows a merge loss); turning it off clears that.
            if picks[index].get():
                explicit_groups.add(index)
            else:
                explicit_groups.discard(index)
        # Resolve the row after the selected group's fresh diff arrives.
        focus_group = index
        current.select(selection())
        if reading is None and current.chosen is not None:
            read_latest()
        show()

    def poll_future(future, on_done):
        nonlocal poll_id
        poll_id = None
        if closed:
            return
        if not future.done():
            poll_id = root.after(50, poll_future, future, on_done)
            return
        on_done()

    def schedule_poll(future, on_done):
        nonlocal poll_id
        if closed:
            return
        poll_id = root.after(50, poll_future, future, on_done)

    def read_latest():
        # One read runs at a time. Selections made meanwhile collapse into the latest one,
        # which starts when the running read ends; closing waits for at most that one read.
        nonlocal reading
        reading = pool.submit(target, http, current.chosen, backup=backup.get())
        future, generation = reading, current.generation
        schedule_poll(future, lambda: finished(future, generation))

    def finished(future, generation):
        nonlocal reading
        if closed:
            return
        reading = None
        try:
            reviewed, error = future.result(), None
        except Exception as exc:
            reviewed, error = None, exc
            if not isinstance(exc, ReviewError):
                access.record_error(exc)
        if error is None and session is not None and getattr(session, "undo_prior", None):
            try:
                session.undo_check(reviewed)
            except ReviewError as exc:
                reviewed, error = None, exc
        if not current.observed(generation, reviewed, error) and current.waiting():
            read_latest()
        elif error is None:
            # A reload (after a failed first read, another group's toggle,
            # the backup box or a partial rejection) may be the first read
            # to show a merge loss. Turn such a group off unless the person
            # explicitly selected it, then read the reduced selection; the
            # lossy observation is never left approvable.
            chosen_now = current.chosen
            if deselect_first_merge_losses(reviewed, chosen_now) \
                    and current.chosen is not None:
                read_latest()
        show()

    issues_check = ttk.Checkbutton(pager, text="注意だけ表示", variable=issues_only, command=schedule_render)
    issues_check.pack(side="left")
    ui.tooltip(issues_check, "警告・削除の行だけ表示します（適用対象は変わりません）．")
    search_trace = query.trace_add("write", schedule_render)

    def clear_search(_event):
        # Escape in the search field clears the filter; it must not reach
        # the window-level Escape binding that closes the whole review.
        query.set("")
        return "break"

    search.bind("<Escape>", clear_search)

    def focus_search(_event):
        if closed:
            return "break"
        try:
            if search.winfo_exists():
                search.focus_set()
        except tk.TclError:
            pass
        return "break"

    find_id = root.bind("<Control-f>", focus_search)
    following = ttk.Button(pager, text="次へ", command=lambda: move_page(1))
    following.pack(side="right")
    previous = ttk.Button(pager, text="前へ", command=lambda: move_page(-1))
    previous.pack(side="right", padx=(0, 6))
    page_label.pack(side="left", expand=True, anchor="w", padx=(14, 0))

    def collect_unsaved_items(*, feedback_sent=False):
        from spsheet_core import task_shell

        selection_changed = bool(groups) and task_shell.selection_differs(
            defaults, current.selected, ignored=rejected_groups)
        backup_changed = backup_box is not None and bool(backup.get())
        feedback_texts = feedback.pending_texts() if feedback is not None else ()
        return close_unsaved_items(
            perm_summary, feedback_texts, feedback_sent=feedback_sent,
            selection_changed=selection_changed, backup_changed=backup_changed,
            permit_changed=bool(permit_var.get())), feedback_texts

    def confirm_close(*, feedback_sent=False):
        # Single discard confirmation for Esc, × and the decline button.
        # Cancelling leaves selections, future permissions, backup and messages intact.
        from spsheet_core import task_shell

        if not session or pending is not None or getattr(shell, "committed", False):
            return True
        items, feedback_texts = collect_unsaved_items(feedback_sent=feedback_sent)
        consequence = "入力したAIへのメッセージは送信されます．" if (
            feedback_sent and feedback_texts) else ""
        return task_shell.confirm_discard(
            root, items, title="入力を破棄", consequence=consequence)

    def close_review(explicit=False, *, confirmed=False):
        reviewed = current.reviewed
        # Esc/× confirm once via shell.before_cancel and pass confirmed=True.
        # The decline button (explicit) confirms once here with feedback_sent=True.
        if session and not confirmed and not confirm_close(feedback_sent=explicit):
            return
        if session and explicit and feedback is not None and not feedback.commit():
            return
        if session and not explicit and feedback is not None:
            feedback.clear()
        batch = reviewed.batch if reviewed else None
        kind = review_close_kind(current.problem, bool(batch) and not batch.requests)
        if session and kind == "problem":
            # Closing on a selection that could not be read is a stop with its reason, not a decline.
            session.error, session.reason, session.stage = current.problem, current.reason, "prepare"
        elif session and kind == "no_change":
            session.no_change = True
        shell.finish(result)

    def reject_groups(indices=None):
        # Confirm first (initially cancel): only consent commits the message
        # and records the veto, so cancelling changes neither.
        if session is None or pending is not None:
            return
        targets = reject_targets(groups, current.selected, rejected_groups, indices)
        if not targets:
            return
        captions = [group_caption(plan, current, groups[i], i, dangers[i], rejected_groups)
                    for i in targets]
        # Rejecting the last group(s) closes the screen without going
        # through close_review, so apply the decline button's judgement
        # here: the message is sent by the commit below (feedback_sent),
        # while a changed selection, the backup choice, a duplicate-append
        # permit and an unsaved future-permission choice would be lost.
        # Both asks run before anything is recorded; cancelling either
        # leaves the veto unrecorded and every input intact.
        closing = reject_closes_screen(len(groups), rejected_groups, targets)
        closing_items, closing_feedback = (
            collect_unsaved_items(feedback_sent=True) if closing else ((), ()))
        discards_input = bool(closing_items)
        if not messagebox.askyesno("変更案を却下",
                                   reject_confirmation_text(captions, discards_input=discards_input),
                                   parent=root, default="no"):
            return
        if discards_input:
            from spsheet_core import task_shell

            consequence = "破棄すると却下は記録されます．" + (
                "AIへのメッセージは記録されます．" if closing_feedback else "")
            if not task_shell.confirm_discard(
                    root, closing_items, title="入力を破棄", consequence=consequence,
                    cancel_note="キャンセルすると画面に戻り，却下は記録されません．"):
                return
        if feedback is not None and not feedback.commit():
            return
        try:
            session.store.reject_groups(plan, [i + 1 for i in targets])
        except (sqlite3.Error, ValueError) as exc:
            access.record_error(exc)
            messagebox.showerror("却下できませんでした", "履歴の記録を確認してください．", parent=root)
            return
        rejected_groups.update(targets)
        explicit_groups.difference_update(targets)
        session.denied_ops = denied_op_numbers(groups, rejected_groups, current.op_ids)
        session.decline_veto = True
        if closing:
            shell.finish(1)
            return
        for index in targets:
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
        # Last gate before anything is sent or committed: if the observation
        # on screen first shows a merge loss for a group the person never
        # explicitly selected, turn it off and re-read instead of sending.
        # (finished() normally does this when the read lands; this covers a
        # synchronous read path that reached the screen without it.)
        if deselect_first_merge_losses(reviewed, chosen):
            if current.chosen is not None:
                read_latest()
            show()
            return
        impact_ticket = None
        if reviewed.ticket.impacts:
            impact_ticket = confirm_impacts(root, reviewed.ticket, chosen.spreadsheet_id, reviewed.title)
            if impact_ticket is not reviewed.ticket or current.reviewed is not reviewed or pending is not None:
                return
        if session and not feedback.commit():
            return
        append_permission = None
        if session is not None and duplicate_state:
            from .engine import append_keys
            try:
                chosen_keys = append_keys(chosen)
            except (ValueError, OverflowError):
                chosen_keys = ()
            if chosen_keys:
                if duplicate_state != "applied" or not permit_var.get():
                    status.configure(text="前回と同じ内容の追記は適用できません．")
                    return
                append_permission = session.authorize_pending_append(chosen)
                if append_permission is False:
                    status.configure(text="前回と同じ内容の追記か確認できないため，適用できません．選択を見直してください．")
                    return
        if session:
            session.freeze()
        if feedback is not None:
            feedback.set_visible(False)
        for widget in controls:
            widget.configure(state="disabled")
        create.destroy()
        create = None
        close.configure(state="disabled", text="閉じる")
        status.configure(text="適用中…")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        # Finalize cycles from earlier Tk reviews on their owning thread before
        # the executor can trigger cyclic collection while preparing the request.
        gc.collect()
        pending = pool.submit(apply_once, http, chosen, reviewed,
                              impact_ticket=impact_ticket,
                              append_permission=append_permission,
                              before_send=session.before_send if session else None,
                              on_approval=session.on_approval if session else None,
                              undo_check=session.undo_check if session is not None
                              and getattr(session, "undo_prior", None) else None)
        schedule_poll(pending, finish)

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
        shell.mark_committed()
        shell.finish(result)

    create = reject_button = None
    if http is not None:
        # refresh() turns the decline into 「閉じる」 when there is nothing to decline.
        buttons = review_frame.decisions(
            layout, on_decline=lambda: close_review(explicit=bool(session)), on_execute=submit, execute_label="適用する",
            on_reject=(lambda: reject_groups()) if session and groups else None,
            reject_label="選択を却下",
            reject_effect="管理画面で解除するまで適用されません．")
        close, create = buttons["decline"], buttons["execute"]
        reject_button = buttons.get("reject")
        ui.tooltip(create, lambda: (
            f"非表示のバックアップ {len(current.reviewed.ticket.backups)} 枚を作ってから，選択した変更を適用します．"
            if current.reviewed and current.reviewed.ticket and current.reviewed.ticket.backups
            else "選択した変更を適用します．適用内容は共有相手にも見えます．"
        ))
        if reject_button is not None:
            ui.tooltip(reject_button, "選択中の変更を却下します（管理画面で解除するまで適用されません）．")
            controls.append(reject_button)
    else:
        close = ttk.Button(footer, text="閉じる", command=lambda: close_review(explicit=bool(session)))
        close.pack(side="left")
    def cleanup_screen():
        # The same root serves the next screen: cancel this screen's timers,
        # poll, Ctrl+F binding and search trace, and drop queued callbacks.
        nonlocal closed, debounce, poll_id, reading
        closed = True
        ui.cancel_after(root, debounce)
        ui.cancel_after(root, poll_id)
        debounce = poll_id = reading = None
        if find_id is not None:
            with suppress(tk.TclError):
                root.unbind("<Control-f>", find_id)
        if search_trace is not None:
            with suppress(tk.TclError):
                query.trace_remove("write", search_trace)

    show()
    shell.bind_window(
        lambda: None if pending is not None else close_review(confirmed=True),
        before_cancel=lambda: confirm_close(feedback_sent=False),
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            shell.wait()
    finally:
        if pending is not None:
            # A Tk callback may have terminated the loop while work was in flight.
            # The executor has joined; preserve the result even with no window left.
            settle()
        cleanup_screen()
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


def send(proposal, *, require_review=False, project=None, retry=False, path=None):
    from spsheet_core import receiver

    # Only a proposal inside its project's changes/ is located by name later.
    file = path.name if project and path is not None else None
    try:
        access.proposal_location(project, file)
    except ValueError:
        file = None
    if receiver.enabled():
        if retry:
            print(RETRY_ON_RECEIVER, file=sys.stderr)
            return 1
        return receiver.submit({"write": asdict(proposal), "review": require_review,
                                "project": project, "file": file})
    return execute_local(proposal, require_review=require_review, project=project, retry=retry, file=file)


def send_undo(request_ref):
    """Ask for the undo of one applied trial by its request reference only."""
    from spsheet_core import receiver

    if receiver.enabled():
        return receiver.submit({"undo_ref": request_ref, "review": True,
                                "project": None, "file": None})
    return execute_undo_local(request_ref=request_ref)


def execute_undo_local(request_ref=None, attempt_id=None, *, project=None, report=print):
    """Run one undo locally (direct terminal or the receiver side)."""
    from . import engine

    def execute(store):
        outcome = undo_flow.process_undo(store, google.writer, request_ref=request_ref,
                                         attempt_id=attempt_id, project=project)
        message = f"結果　{outcome.message}"
        if outcome.reason:
            message += f"　理由: {results.REASONS[outcome.reason]}"
        if outcome.stage:
            message += f"　段階: {results.STAGES[outcome.stage]}"
        try:
            report(message)
        except Exception as exc:
            access.record_error(exc, stage="execute")
        return outcome

    return access.run(execute, store_class=engine.Store, report=report)


def execute_local(proposal, *, require_review, project, report=print, retry=False, file=None):
    from . import engine

    with results.proposal_file.set((project, file) if file else None):
        return _execute_local(proposal, require_review=require_review, project=project,
                              report=report, retry=retry, engine=engine)


def _execute_local(proposal, *, require_review, project, report, retry, engine):

    def execute(store):
        if isinstance(proposal, GasPlan):
            outcome = gas.process(store, proposal, project, retry=retry)
        else:
            outcome = engine.process(store, proposal, google.writer, require_review=require_review,
                                     project=project, retry=retry)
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
        try:
            report(message)
        except Exception as exc:
            # Displaying the settled result must not replace its effect verdict.
            access.record_error(exc, stage="execute")
        return outcome

    return access.run(execute, store_class=engine.Store, report=report)


def _plan_argparse_hint(error):
    """Map plan CLI argparse failures to safe fixed hints without echoing raw arguments."""
    for token, text in (
        ("-o/--output", "提案の保存先を -o/--output で指定してください．"),
        ("--send-for-review", "--send と --send-for-review は同時に指定できません．"),
        ("--send", "--send と --send-for-review は同時に指定できません．"),
        ("--request-undo", "取り消しは --request-undo だけを指定してください．"),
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
    result = _main(argv, expected_ref=expected_ref)
    return result.code if isinstance(result, results.Outcome) else result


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
    plan.description = ("通常の提案では --changes と -o が必須です．GASの変更案には --project も必要です．"
                        "取り消しは --request-undo だけを指定します．")
    plan.add_argument("--request-undo",
                      help="取り消す適用済み変更の依頼番号（R-…）．通常の提案作成とは排他です")
    plan.add_argument("--changes", help="Sheets または GAS の変更案を記述したJSONファイル．既存タブの固定範囲・表示・タブ色には sheet_id:番号 を使えます．checks には照合専用の範囲を指定します")
    plan.add_argument("-o", "--output",
                      help="保存する提案ファイル名（既存ファイルは上書きしない）")
    commands.add_parser("review", help="提案だけをオフラインで確認").add_argument(
        "file", type=Path, help="提案ファイル")
    commands.add_parser("apply", help="人が接続先と提案を確認して適用").add_argument(
        "file", type=Path, nargs="?", help="提案ファイル．省略時は画面で選ぶ")
    retry_parser = commands.add_parser("retry", help="適用前に停止した変更の再確認")
    retry_parser.add_argument("file", type=Path, help="前回と同じ提案ファイル")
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
                return results.Outcome("invalid", reason="write_arguments_invalid",
                                       stage="prepare", hint=_plan_argparse_hint(line))
            raise
    else:
        args = vars(parser.parse_args(argv))
    command = args.pop("command")

    def plan_invalid(message, hint):
        if results.request_ref.get() is not None:
            return results.Outcome("invalid", reason="write_arguments_invalid",
                                   stage="prepare", hint=hint)
        parser.error(message)

    try:
        if command == "plan":
            args.pop("result_format")
            request_undo = args.pop("request_undo")
            path = args.pop("output")
            require_review = args.pop("send_for_review")
            sending = args.pop("send") or require_review
            source = args.pop("changes")
            project = args.pop("project")
            if request_undo is not None:
                if source is not None or path is not None or sending or project is not None:
                    return plan_invalid(
                        "--request-undo は通常の提案作成と同時に指定できません．",
                        "取り消しは --request-undo だけを指定してください．")
                if not re.fullmatch(r"R-[0-9a-f]{32}", request_undo):
                    return plan_invalid(
                        "依頼番号を確認してください．",
                        "取り消す変更の依頼番号を --request-undo で指定してください．")
                return send_undo(request_undo)
            if source is None or path is None:
                if path is None:
                    return plan_invalid(
                        "提案の保存先を -o/--output で指定してください．",
                        "提案の保存先を -o/--output で指定してください．")
                return plan_invalid(
                    "--changes に下書きJSONファイルを指定してください．",
                    "--changes に下書きJSONファイルを指定してください．")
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
                    return results.Outcome("invalid", reason=exc.reason, stage="prepare",
                                           proposed_count=len(proposal.edits), hint=hint)
            try:
                proposal.save(path)
            except FileExistsError:
                return plan_invalid("同名のファイルがあります．別の保存先を指定してください．",
                                    "保存先に同名のファイルがあります．-o/--output に別のファイル名を指定してください．")
            except ValueError as exc:
                return plan_invalid(str(exc), _plan_draft_hint(exc))
            except OSError:
                if results.request_ref.get() is not None:
                    return results.Outcome("invalid", reason="local_io", stage="prepare")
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
            return results.Outcome("invalid", reason="local_io", stage="prepare")
        parser.error("提案ファイルを読み書きできません．")
    except ValueError as exc:
        parser.error(str(exc))
    if command == "plan":
        if sending:
            return send(proposal, require_review=require_review,
                        project=project.name if project else None, path=path)
        print("原本には未適用です．" if isinstance(proposal, GasPlan) else "シートには未接続・未適用です．")
        print("人がターミナルで次のコマンドを実行し，提案ファイルを選んでください．")
        print("uv run --locked --no-sync spsheet-write apply")
        return results.Outcome("proposal_saved")
    if command == "apply":
        return send(proposal, require_review=True, project=projects.proposal_project(path), path=path)
    if command == "retry":
        if expected_ref is not None:
            from .engine import fingerprint
            if fingerprint(proposal) != expected_ref:
                parser.error("選択した履歴と変更案が一致しません．元の提案ファイルを選択してください．")
        return send(proposal, require_review=True, project=projects.proposal_project(path), retry=True, path=path)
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
