"""Immutable approval values for a reviewed Sheets batch."""
from dataclasses import asdict, dataclass
import hashlib
import json
import secrets

from spsheet_core.outcome import REASONS
from .changes import ChangePlan, ReviewError, ReviewRow, review_rows


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def observation(reviewed):
    title, meta, previous, removed = reviewed.state()
    cells = None if previous is None else [([*key], value) for key, value in sorted(previous.items())]
    return canonical([title, meta, cells, removed])


@dataclass(frozen=True)
class ValidatedProposal:
    proposal_ref: str
    ordered_op_ids: tuple[int, ...]


@dataclass(frozen=True)
class Selection:
    proposal: ValidatedProposal
    ordered_op_ids: tuple[int, ...]
    targets: bytes
    prerequisites: bytes


@dataclass(frozen=True)
class ReviewTicket:
    selection: Selection
    observed: bytes
    render_model: tuple
    warnings: tuple[str, ...]
    decision_class: str
    payload: bytes
    stamp: str
    allocation: int | None = None
    allocations: tuple[tuple[str, int], ...] = ()

    @property
    def proposal_ref(self):
        return self.selection.proposal.proposal_ref

    @property
    def ordered_op_ids(self):
        return self.selection.ordered_op_ids

    @property
    def targets(self):
        return self.selection.targets

    @property
    def prerequisites(self):
        return self.selection.prerequisites


@dataclass(frozen=True)
class Approved:
    ticket: ReviewTicket
    origin: str


def proposal_ref(plan):
    source = getattr(plan, "_source_proposal", plan)
    if source is not plan:
        return proposal_ref(source)
    value = asdict(plan)
    value.pop("purpose", None)
    for item in value.get("changes", []):
        item.pop("group", None)
    return digest(canonical(value))


def issue(plan, reviewed, *, allocation=None):
    observed = observation(reviewed)
    if isinstance(plan, ChangePlan):
        requests = reviewed.batch.requests
        allocations = tuple((r["addSheet"]["properties"]["title"],
                             r["addSheet"]["properties"]["sheetId"])
                            for r in requests if "addSheet" in r)
        allocation = None
        selected = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
        source = getattr(plan, "_source_proposal", plan)
        original = tuple(range(len(source.changes)))
        if source is not plan and (
                any(type(i) is not int or not 0 <= i < len(original) for i in selected)
                or tuple(sorted(set(selected))) != selected
                or source.spreadsheet_id != plan.spreadsheet_id
                or canonical(source.tabs) != canonical(plan.tabs)
                or canonical([source.changes[i] for i in selected]) != canonical(plan.changes)):
            raise ReviewError(REASONS["selection_changed"], reason="selection_changed")
        ids = {**plan.tabs, **dict(allocations)}
        targets = [{"sheet": item["sheet"], "id": ids[item["sheet"]],
                    "op": item["op"], "range": item.get("range")}
                   for item in plan.changes]
        prerequisites = {"tabs": plan.tabs, "observed": digest(observed)}
        render = tuple(review_rows(plan, reviewed.batch, reviewed.previous, reviewed.removed))
        warnings = tuple(name for name, active in (
            ("deletion_or_clear", bool(reviewed.batch.deletions)),
            ("existing_value_overwrite", bool(reviewed.batch.overwrites)),
            ("formula", reviewed.batch.formulas),
            ("rich_text_loss", bool(reviewed.batch.rich)),
        ) if active)
    else:
        occupied = {sheet["properties"]["sheetId"] for sheet in reviewed.meta["sheets"]}
        original = (0,)
        if allocation is None:
            allocation = secrets.randbelow(2**31 - 1) + 1
            while allocation in occupied:
                allocation = secrets.randbelow(2**31 - 1) + 1
        elif allocation in occupied:
            raise ReviewError("追加先のタブIDが使用されています．再レビューしてください．")
        requests = plan.batch(allocation)["requests"]
        allocations = ()
        selected = (0,)
        targets = [{"sheet": plan.title, "id": allocation, "op": "pivot", "range": plan.area}]
        prerequisites = {"source_id": plan.source_id, "source": plan.source,
                         "catalog": [(s["properties"]["sheetId"], s["properties"]["title"],
                                      s["properties"].get("sheetType"))
                                     for s in reviewed.meta["sheets"]],
                         "observed": digest(observed)}
        render = tuple(ReviewRow(line) for line in plan.summary().splitlines())
        warnings = ()
    payload = reviewed.batch.payload if isinstance(plan, ChangePlan) else canonical({"requests": requests})
    # Avoid serializing the same potentially long operation label for every cell.
    render_bytes = canonical([(row.text, row.tag, row.op_id, row.role) for row in render])
    decision_class = "review_required" if warnings else "ordinary"
    target_bytes = canonical(targets)
    prerequisite_bytes = canonical(prerequisites)
    ref = proposal_ref(plan)
    validated = ValidatedProposal(ref, original)
    selection = Selection(validated, selected, target_bytes, prerequisite_bytes)
    stamp = digest(canonical({"namespace": "ticket/v2", "proposal_ref": ref,
                              "ordered_op_ids": selected, "targets": digest(target_bytes),
                              "prerequisites": digest(prerequisite_bytes),
                              "observed": digest(observed), "render_model": digest(render_bytes),
                              "warnings": warnings, "decision_class": decision_class,
                              "allocations": allocations, "allocation": allocation,
                              "payload": digest(payload)}))
    return ReviewTicket(selection, observed, render, warnings, decision_class,
                        payload, stamp, allocation, allocations)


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
