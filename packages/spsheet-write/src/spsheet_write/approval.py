"""Immutable approval values for a reviewed Sheets batch."""
from dataclasses import dataclass, replace
from datetime import datetime
import hashlib

from spsheet_core.outcome import REASONS
from .plan import proposal_fields
from .changes import (ReviewError, ReviewRow, canonical, review_rows, compile_changes,
                      omit_unchanged, check_batch_budget)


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
    backup_stamp: str = ""
    backups: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Approved:
    ticket: ReviewTicket
    origin: str
    impact_ticket: ReviewTicket | None = None

    def __post_init__(self):
        if self.ticket.impacts and (self.origin != "human" or self.impact_ticket is not self.ticket):
            raise ReviewError("現在の削除対象と影響先への追加承認が必要です．", reason="manual_review_required")


def backup_sources(plan, unchanged=()):
    """Existing tabs the selection changes; `unchanged` holds change indices that send nothing."""
    covered = {item["source"] for item in plan.changes if item["op"] == "duplicate"
               and item.get("hidden") and item["sheet"].startswith("_BACKUP_")}
    return list(dict.fromkeys(item["sheet"] for index, item in enumerate(plan.changes)
                              if item["sheet"] in plan.tabs and item["sheet"] not in covered
                              and index not in unchanged))


def issue(plan, reviewed, *, backup=False, previous_ticket=None):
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
    stamp, backups = "", ()
    if backup and requests and (sources := backup_sources(plan, reviewed.batch.unchanged)):
        stamp = previous_ticket.backup_stamp if previous_ticket else datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = f"_BACKUP_{stamp}_"
        copies = [dict(op="duplicate", source=key, hidden=True,
                       sheet=(prefix + reviewed.batch.names[plan.tabs[key]])[:100].rstrip())
                  for key in sources]
        backup_plan = replace(plan, changes=copies, checks=[])
        batch = compile_changes(backup_plan, reviewed.meta,
                                allocations=dict(previous_ticket.backups) if previous_ticket else None)
        backups = tuple((r["duplicateSheet"]["newSheetName"], r["duplicateSheet"]["newSheetId"])
                        for r in batch.requests)
        if ({gid for _, gid in backups} & {gid for _, gid in allocations}
                or {n.casefold() for n, _ in backups} & {n.casefold() for n, _ in allocations}):
            raise ReviewError("バックアップと新規タブが重複します．", reason="request_invalid")
        omit_unchanged(backup_plan, batch, {})
        payload = check_batch_budget(replace(batch, requests=batch.requests + requests))
        notes = tuple(ReviewRow("変更前にバックアップ　" + line, "warn") for line in batch.lines)
        render = render[:2] + notes + render[2:]
    ref = hashlib.sha256(canonical(proposal_fields(source))).hexdigest()
    return ReviewTicket(ref, proposed_count, selected, canonical(targets), canonical(prerequisites),
                        observed, render, warnings, payload, allocations, impacts, stamp, backups)


def approve(ticket, origin="human", *, impact_ticket=None):
    if ticket.backups and origin != "human":
        raise ReviewError("追加したバックアップには人の確認が必要です．", reason="manual_review_required")
    if origin not in ("human", "policy"):
        raise ValueError("承認元を確認してください．")
    return Approved(ticket, origin, impact_ticket)


def validate(approved, plan, reviewed):
    ticket = approved.ticket
    # A caller reusing the preview may have edited its mutable display rows.
    if reviewed.ticket is ticket and reviewed.batch is not None:
        batch = compile_changes(plan, reviewed.meta, allocations=dict(ticket.allocations))
        omit_unchanged(plan, batch, reviewed.previous or {})
        reviewed = reviewed._replace(batch=batch)
    fresh = issue(plan, reviewed, backup=bool(ticket.backups), previous_ticket=ticket)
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
