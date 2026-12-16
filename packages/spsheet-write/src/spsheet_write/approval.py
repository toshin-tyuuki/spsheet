"""Immutable approval values for a reviewed Sheets batch."""
from dataclasses import dataclass
import hashlib
import secrets

from spsheet_core.outcome import REASONS
from .plan import proposal_fields
from .changes import ChangePlan, ReviewError, ReviewRow, canonical, review_rows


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
    allocation: int | None = None
    allocations: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Approved:
    ticket: ReviewTicket
    origin: str


def issue(plan, reviewed, *, allocation=None):
    observed = observation(reviewed)
    source = getattr(plan, "_source_proposal", plan)
    if isinstance(plan, ChangePlan):
        requests = reviewed.batch.requests
        allocations = tuple((r["addSheet"]["properties"]["title"],
                             r["addSheet"]["properties"]["sheetId"])
                            for r in requests if "addSheet" in r)
        allocation = None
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
        warnings = tuple(name for name, active in (
            ("deletion_or_clear", bool(reviewed.batch.deletions)),
            ("existing_value_overwrite", bool(reviewed.batch.overwrites)),
            ("formula", reviewed.batch.formulas),
            ("rich_text_loss", bool(reviewed.batch.rich)),
        ) if active)
    else:
        occupied = {sheet["properties"]["sheetId"] for sheet in reviewed.meta["sheets"]}
        proposed_count = 1
        if allocation is None:
            allocation = secrets.randbelow(2**31 - 1) + 1
            while allocation in occupied:
                allocation = secrets.randbelow(2**31 - 1) + 1
        elif allocation in occupied:
            raise ReviewError("追加先のタブIDが使用されています．再レビューしてください．", reason="observation_changed")
        requests = plan.batch(allocation)["requests"]
        allocations = ()
        selected = (0,)
        targets = [{"sheet": plan.title, "id": allocation, "op": "pivot", "range": plan.area}]
        prerequisites = {"source_id": plan.source_id, "source": plan.source,
                         "catalog": [(s["properties"]["sheetId"], s["properties"]["title"],
                                      s["properties"].get("sheetType"))
                                     for s in reviewed.meta["sheets"]]}
        render = tuple(ReviewRow(line) for line in plan.summary().splitlines())
        warnings = ()
    payload = reviewed.batch.payload if isinstance(plan, ChangePlan) else canonical({"requests": requests})
    ref = hashlib.sha256(canonical(proposal_fields(source))).hexdigest()
    return ReviewTicket(ref, proposed_count, selected, canonical(targets), canonical(prerequisites),
                        observed, render, warnings, payload, allocation, allocations)


def approve(ticket, origin="human"):
    if origin not in ("human", "policy"):
        raise ValueError("承認元を確認してください．")
    return Approved(ticket, origin)


def validate(approved, plan, reviewed):
    ticket = approved.ticket
    # A caller reusing the preview may have edited its mutable display rows.
    if reviewed.ticket is ticket and reviewed.batch is not None:
        from .changes import compile_changes, omit_unchanged
        batch = compile_changes(plan, reviewed.meta, allocations=dict(ticket.allocations))
        omit_unchanged(plan, batch, reviewed.previous or {})
        reviewed = reviewed._replace(batch=batch)
    fresh = issue(plan, reviewed, allocation=ticket.allocation)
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
