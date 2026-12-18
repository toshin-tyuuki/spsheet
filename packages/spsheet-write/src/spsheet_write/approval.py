"""Immutable approval values for a reviewed Sheets batch."""
from dataclasses import dataclass
import hashlib

from spsheet_core.outcome import REASONS
from .plan import proposal_fields
from .changes import ReviewError, ReviewRow, canonical, review_rows


def observation(reviewed):
    previous = reviewed.previous
    cells = None if previous is None else [([*key], value) for key, value in sorted(previous.items())]
    return canonical([reviewed.title, reviewed.meta, cells, reviewed.removed])


@dataclass(frozen=True)
class ReviewTicket:
    """Compare frozen values directly; no secondary, independently mutable fingerprint."""
    proposal_ref: str
    proposed_count: int
    ordered_op_ids: tuple[int, ...]
    targets: bytes
    prerequisites: bytes
    observed: bytes
    render_model: tuple[ReviewRow, ...]
    warnings: tuple[str, ...]
    payload: bytes
    allocations: tuple[tuple[str, int], ...] = ()
    impacts: tuple[str, ...] = ()


@dataclass(frozen=True)
class Approved:
    ticket: ReviewTicket
    origin: str
    impact_ticket: ReviewTicket | None = None

    def __post_init__(self):
        if self.ticket.impacts and (self.origin != "human" or self.impact_ticket is not self.ticket):
            raise ReviewError("現在の削除対象と影響先への追加承認が必要です．", reason="manual_review_required")


def issue(plan, reviewed):
    observed = observation(reviewed)
    source = getattr(plan, "_source_proposal", plan)
    requests = reviewed.batch.requests
    allocations = tuple((r["addSheet"]["properties"]["title"],
                         r["addSheet"]["properties"]["sheetId"])
                        for r in requests if "addSheet" in r)
    allocations += tuple((r["duplicateSheet"]["newSheetName"], r["duplicateSheet"]["newSheetId"])
                         for r in requests if "duplicateSheet" in r)
    selected = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
    proposed_count = len(source.changes)
    if source is not plan and (
            any(type(i) is not int or not 0 <= i < proposed_count for i in selected)
            or tuple(sorted(set(selected))) != selected
            or source.spreadsheet_id != plan.spreadsheet_id
            or canonical(source.checks) != canonical(plan.checks)
            or canonical(source.tabs) != canonical(plan.tabs)
            or canonical([source.changes[i] for i in selected]) != canonical(plan.changes)):
        raise ReviewError(REASONS["selection_changed"], reason="selection_changed")
    ids = {**plan.tabs, **dict(allocations)}
    targets = [{"sheet": item["sheet"], "id": ids[item["sheet"]],
                "op": item["op"], "range": item.get("range")}
               for item in plan.changes]
    prerequisites = [plan.tabs, plan.checks]
    render = tuple(review_rows(plan, reviewed.batch, reviewed.previous, reviewed.removed))
    impacts = tuple(f"{reviewed.batch.lines[number-1]}　→　{detail}" for number, detail in reviewed.impacts)
    render += tuple(ReviewRow("削除の影響　" + text, "danger") for text in impacts)
    warnings = tuple(name for name, active in (
        ("deletion_or_clear", bool(reviewed.batch.deletions)),
        ("existing_value_overwrite", bool(reviewed.batch.overwrites)),
        ("formula", reviewed.batch.formulas),
        ("rich_text_loss", bool(reviewed.batch.rich)),
    ) if active)
    payload = reviewed.batch.payload
    ref = hashlib.sha256(canonical(proposal_fields(source))).hexdigest()
    return ReviewTicket(ref, proposed_count, selected, canonical(targets), canonical(prerequisites),
                        observed, render, warnings, payload, allocations, impacts)


def approve(ticket, origin="human", *, impact_ticket=None):
    if origin not in ("human", "policy"):
        raise ValueError("承認元を確認してください．")
    return Approved(ticket, origin, impact_ticket)


def validate(approved, plan, reviewed):
    ticket = approved.ticket
    # A caller reusing the preview may have edited its mutable display rows.
    if reviewed.ticket is ticket and reviewed.batch is not None:
        from .changes import compile_changes, omit_unchanged
        batch = compile_changes(plan, reviewed.meta, allocations=dict(ticket.allocations))
        omit_unchanged(plan, batch, reviewed.previous or {})
        reviewed = reviewed._replace(batch=batch)
    fresh = issue(plan, reviewed)
    if fresh != ticket:
        # Diagnose only after the full immutable-ticket comparison failed. Never
        # return differing values, sheet names, labels or raw payload bytes.
        if fresh.proposal_ref != ticket.proposal_ref or fresh.ordered_op_ids != ticket.ordered_op_ids:
            reason = "selection_changed"
        elif fresh.observed != ticket.observed:
            reason = "observation_changed"
        elif fresh.payload != ticket.payload:
            reason = "payload_mismatch"
        else:
            reason = "approval_mismatch"
        raise ReviewError(REASONS[reason], reason=reason)
    return ticket.payload
