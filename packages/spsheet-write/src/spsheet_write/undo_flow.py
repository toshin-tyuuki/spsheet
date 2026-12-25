"""Resolve one applied trial and run its undo through the ordinary write path.

The AI may name only the original request reference; a person in the
management screen may name the selected history row. Either way the prior
trial must be unique, APPLIED, and still hold an unexpired undo snapshot
for the same book. The restored values stay in memory: the built plan goes
through the normal claim, review and send path and is never written to a
file or returned to the AI.
"""

import re
from dataclasses import dataclass

from spsheet_core import outcome

from .changes import ChangePlan, ReviewError, observe
from .undo import build_undo_plan, parse_undo_payload

__all__ = [
    "UNDO_NOTICE",
    "UndoContext",
    "UndoTarget",
    "live_tabs",
    "prepare_undo_plan",
    "process_undo",
    "resolve_undo_target",
]

UNDO_NOTICE = (
    "取り消しは，記録されたセルだけを元に戻します．記録されなかった操作・項目は変わりません．"
    "適用後に変わったセルがあれば，取り消しを中止します．"
)
_REQUEST_REF = re.compile(r"R-[0-9a-f]{32}")


@dataclass(frozen=True)
class UndoTarget:
    attempt_id: str
    book: str
    payload: dict


@dataclass(frozen=True)
class UndoContext:
    prior_attempt_id: str
    book: str
    payload: dict


def _unresolvable():
    raise ReviewError(
        "取り消す変更を確認できません．管理画面の「依頼の記録」で状態を確認してください．", reason="request_invalid"
    )


def resolve_undo_target(store, *, request_ref=None, attempt_id=None):
    """The unique APPLIED trial named by request ref (AI) or attempt (human)."""
    if (request_ref is None) == (attempt_id is None):
        _unresolvable()
    if request_ref is not None:
        if not isinstance(request_ref, str) or not _REQUEST_REF.fullmatch(request_ref):
            _unresolvable()
        rows = store.db.execute(
            "SELECT attempt_id,book,state FROM attempts WHERE request_ref=?", (request_ref,)
        ).fetchall()
        if len(rows) != 1:
            _unresolvable()
        target_id, book, state = rows[0]
    else:
        if not isinstance(attempt_id, str) or not attempt_id:
            _unresolvable()
        row = store.db.execute(
            "SELECT attempt_id,book,state FROM attempts WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if row is None:
            _unresolvable()
        target_id, book, state = row
    if state != "APPLIED":
        _unresolvable()
    # undo_snapshot enforces APPLIED, the recorded book and the retention
    # window; an expired, deleted or mismatched record reads as absent.
    payload = store.undo_snapshot(target_id)
    if not isinstance(payload, dict) or payload.get("v") != 1:
        _unresolvable()
    return UndoTarget(target_id, book, payload)


def live_tabs(http, book):
    """Current tab title -> sheet ID for one book, from one metadata read."""
    meta = observe(http, book)
    tabs = {}
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {}) if isinstance(sheet, dict) else {}
        gid, title = props.get("sheetId"), props.get("title")
        if (
            type(gid) is not int
            or gid < 0
            or not isinstance(title, str)
            or not title
            or title in tabs
            or gid in tabs.values()
        ):
            raise ReviewError("対象ファイルとタブを確認できません．変更を適用しません．", reason="target_changed")
        tabs[title] = gid
    if not tabs:
        raise ReviewError("対象ファイルとタブを確認できません．変更を適用しません．", reason="target_changed")
    return tabs


def prepare_undo_plan(target, tabs):
    """Normal in-memory proposal restoring every recorded field, as one group."""
    plan = build_undo_plan(target.payload, spreadsheet_id=target.book, tabs=tabs)
    changes = []
    for item in plan.changes:
        item = dict(item)
        item["group"] = "取り消し"
        changes.append(item)
    return ChangePlan(plan.spreadsheet_id, plan.purpose, dict(plan.tabs), changes, plan.checks)


def process_undo(store, connect, *, request_ref=None, attempt_id=None, project=None):
    """Build the undo proposal for one applied trial and run it for review."""
    from . import engine

    try:
        target = resolve_undo_target(store, request_ref=request_ref, attempt_id=attempt_id)
        # Only a managed tab is judged by its name. Otherwise a forbidden book is not even read.
        gids = {cell[0] for cell in parse_undo_payload(target.payload).cells}
        managed = {gid for (gid,) in store.db.execute("SELECT gid FROM managed WHERE book=?", (target.book,))}
        plan = prepare_undo_plan(target, {f"タブ{gid}": gid for gid in gids})
        if gids & managed or store.decide(plan) != "禁止":
            plan = prepare_undo_plan(target, live_tabs(connect(), target.book))
    except ReviewError as exc:
        return outcome.Outcome("rejected", str(exc), reason=exc.reason, stage="prepare", backend="sheets")
    except Exception as exc:
        from spsheet_core import access

        access.record_error(exc, stage="prepare")
        return outcome.Outcome(
            "rejected",
            "取り消す変更を確認できません．",
            reason=outcome.reason_for(exc),
            stage="prepare",
            backend="sheets",
        )
    context = UndoContext(target.attempt_id, target.book, target.payload)
    return engine.process(store, plan, connect, require_review=True, project=project, undo_context=context)
