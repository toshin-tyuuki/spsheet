"""Sheets review state, approval and dispatch. No Tk objects or event loop."""

from spsheet_core import access, google
from spsheet_core import outcome as results

from .approval import approve, issue, validate
from .changes import (
    ReviewError,
    ReviewRow,
    SendRejected,
    compile_changes,
    keep_seen_results,
    selected_plan,
    snapshot,
)

UNSENT = "適用直前の照合または送信の準備に失敗しました．変更は送信していません．通信と履歴の保存先を確認してください．"


def target(http, plan, *, allocations=None, backup=False):
    reviewed = snapshot(http, plan, allocations=allocations)
    return reviewed._replace(ticket=issue(plan, reviewed, backup=backup))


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


def apply_once(
    http,
    plan,
    reviewed,
    *,
    before_send=None,
    on_approval=None,
    approval_origin="human",
    impact_ticket=None,
    append_permission=None,
    undo_check=None,
):
    if reviewed.ticket is None:
        raise ReviewError("承認対象の取得結果がありません．変更案を再確認してください．", reason="approval_mismatch")
    approved = approve(
        reviewed.ticket, approval_origin, impact_ticket=impact_ticket, append_permission=append_permission
    )
    if undo_check is not None:
        # An undo binds to the observation on screen, human approval only.
        if approved.origin != "human":
            raise ReviewError("取り消しには人の確認が必要です．", reason="manual_review_required")
        undo_check(reviewed)
    if on_approval:
        on_approval(approved)
    if approved.ticket.payload == b'{"requests":[]}':
        return None
    # validate() rebuilds a ticket from this fresh observation exactly once.
    fresh = snapshot(http, plan, allocations=dict(approved.ticket.allocations))
    if fresh.previous and reviewed.previous:
        fresh = fresh._replace(previous=keep_seen_results(fresh.previous, reviewed.previous))
    try:
        payload = validate(approved, plan, fresh)
    except ReviewError:
        raise
    except ValueError:
        raise ReviewError(results.REASONS["approval_mismatch"], reason="approval_mismatch") from None
    if undo_check is not None:
        # The same conflict check against the fresh just-before-send read.
        undo_check(fresh)
    google.prepare_write(http, plan.spreadsheet_id)
    if before_send:
        before_send(plan, fresh._replace(ticket=approved.ticket))
    send_batch(http, plan.spreadsheet_id, payload)
    return fresh.batch.gid


class ReviewSelection:
    """What the review screen may approve: the latest selection and only its own observation.

    Has no Tk. The screen reports each selection and each finished read; a read started for an
    older selection is never approvable, and a failed read keeps its fixed reason until the
    selection changes.
    """

    def __init__(self, plan, groups, selected, analyses=None):
        self.plan, self.groups = plan, groups
        self._analysis_cache = {} if analyses is None else analyses
        self.op_ids = getattr(plan, "_op_ids", range(len(plan.changes))) if groups else ()
        self._drafts = None
        self.names = {}  # live tab titles by ID, for display only
        self.title = None  # spreadsheet title from the latest read, for display only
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
            self.chosen = selected_plan(
                self.plan, self.groups, list(self.selected), _analysis_cache=self._analysis_cache
            )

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
            if isinstance(getattr(reviewed, "title", None), str):
                self.title = reviewed.title
            seen = getattr(getattr(reviewed, "batch", None), "names", None)
            if isinstance(seen, dict) and seen.items() - self.names.items():
                self.names.update(seen)
                self._drafts = None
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

    def feedback_labels(self):
        return {i + 1: f"変更 {i + 1}" for i in self.op_ids}

    def tab_title(self, name):
        """The live title for a `sheet_id:` key once a read has seen it; other names as given."""
        if name.startswith("sheet_id:"):
            return self.names.get(self.plan.tabs.get(name), name)
        return name

    def rows(self):
        """Selected groups from their observation, the rest from the proposal alone."""
        reviewed = self.reviewed
        lines = []
        if reviewed and reviewed.ticket:
            lines.append(ReviewRow(f"接続先　{reviewed.title}", "heading"))
            model = reviewed.ticket.render_model
            lines.extend((model[0], *model[2:]))
        elif not self.groups:
            lines.extend(ReviewRow(line) for line in self.plan.summary().splitlines())
        else:
            lines.append(ReviewRow(f"目的　{self.plan.purpose}", "heading"))
        left_out = [i for group, on in zip(self.groups, self.selected) if not on for i in group]
        if left_out:
            if self._drafts is None:
                self._drafts = compile_changes(self.plan, titles=self.names).lines
            lines.append(ReviewRow("未選択の変更（選択すると現在の値を取得して表示します）", "heading"))
            for i in left_out:
                operation, *extra = self._drafts[i].split("\n")
                lines.append(ReviewRow(operation, "excluded", operation, self.op_ids[i], "operation"))
                lines.extend(ReviewRow(text, "excluded", operation, self.op_ids[i], "detail") for text in extra)
        return lines


def settle_review(future, session):
    """Record the completed send before the window presents its result."""
    try:
        gid = future.result()
    except ReviewError as exc:
        if session and not session.submitted:
            session.error, session.reason = str(exc), exc.reason
        return 1, str(exc)
    except SendRejected as exc:
        if session:
            session.rejected = exc
        return 1, str(exc)
    except Exception as exc:
        access.record_error(exc)
        if session:
            session.reason = results.reason_for(exc)
            if not session.submitted:
                session.error = UNSENT
                return 1, UNSENT
        return 3, "適用結果を確認できません．再送せず対象ファイルと履歴を確認してください．"
    if session:
        try:
            session.applied(gid)
        except Exception as exc:
            access.record_error(exc)
            session.reason = results.reason_for(exc)
            return 3, "変更は適用済みです．履歴と許可の保存状態を確認してください．"
        if session.grant_result == "conflict":
            return (
                0,
                "変更は適用済みです．許可の更新が競合しました．今回の変更を再送せず，管理画面で許可を確認してください．",
            )
        if session.grant_result == "failed":
            return (
                0,
                "変更は適用済みです．許可を保存できませんでした．今回の変更を再送せず，管理画面で許可を確認してください．",
            )
    return 0, "変更を適用しました．シートを開いて結果を確認してください．"
