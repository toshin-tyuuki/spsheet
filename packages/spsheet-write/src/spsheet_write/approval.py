"""Immutable approval values for a reviewed Sheets batch."""

import hashlib
from dataclasses import dataclass, replace
from datetime import datetime

from spsheet_core.outcome import REASONS

from .changes import (
    ReviewError,
    ReviewRow,
    canonical,
    check_batch_budget,
    check_ordered_cell_budget,
    compile_changes,
    omit_unchanged,
    review_rows,
    tab_key,
)
from .plan import proposal_fields


def observation(reviewed):
    """Fixed-length pin of the reviewed state.

    Snapshots carry a digest over the raw fetched cells, computed before
    retention projection, so comparing tickets never re-serializes the
    retained cells. The fallback covers hand-built reviews in tests.
    """
    digest = getattr(reviewed, "observed_digest", b"")
    if digest:
        return digest
    previous = reviewed.previous
    cells = None if previous is None else [([*key], value) for key, value in sorted(previous.items())]
    return hashlib.sha256(canonical([reviewed.title, reviewed.meta, cells, reviewed.removed])).digest()


@dataclass(frozen=True)
class ReviewTicket:
    """Compare frozen values directly; ``observed`` is a SHA-256 digest."""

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
    # (prior_attempt_id, semantic_key) recorded by the confirmation screen for
    # one deliberate identical re-append; automatic approval can never carry it.
    append_permission: tuple[str, str] | None = None

    def __post_init__(self):
        if self.ticket.impacts and (self.origin != "human" or self.impact_ticket is not self.ticket):
            raise ReviewError("現在の削除対象と影響先への追加承認が必要です．", reason="manual_review_required")
        if self.append_permission is not None and (
            self.origin != "human"
            or not isinstance(self.append_permission, tuple)
            or len(self.append_permission) != 2
            or not all(isinstance(item, str) and item for item in self.append_permission)
        ):
            raise ReviewError("同じ内容の追記の許可は確認画面でのみ付けられます．", reason="manual_review_required")


def backup_sources(plan, unchanged=()):
    """Existing tabs the selection changes; `unchanged` holds change indices that send nothing."""
    covered = {
        item["source"]
        for item in plan.changes
        if item["op"] == "duplicate" and item.get("hidden") and item["sheet"].startswith("_BACKUP_")
    }
    return list(
        dict.fromkeys(
            item["sheet"]
            for index, item in enumerate(plan.changes)
            if item["sheet"] in plan.tabs and item["sheet"] not in covered and index not in unchanged
        )
    )


def _unique_backup_name(prefix, title, used):
    base = (prefix + title)[:100].rstrip()
    name, suffix = base, 1
    while tab_key(name) in used:
        suffix += 1
        tail = f"_{suffix}"
        name = base[: 100 - len(tail)].rstrip() + tail
    used.add(tab_key(name))
    return name


def _request_allocations(requests):
    allocations = tuple(
        (r["addSheet"]["properties"]["title"], r["addSheet"]["properties"]["sheetId"])
        for r in requests
        if "addSheet" in r
    )
    allocations += tuple(
        (r["duplicateSheet"]["newSheetName"], r["duplicateSheet"]["newSheetId"])
        for r in requests
        if "duplicateSheet" in r
    )
    return allocations


def _check_selection(source, plan, selected, proposed_count):
    if source is not plan and (
        any(type(i) is not int or not 0 <= i < proposed_count for i in selected)
        or tuple(sorted(set(selected))) != selected
        or source.spreadsheet_id != plan.spreadsheet_id
        or canonical(source.checks) != canonical(plan.checks)
        or canonical(source.tabs) != canonical(plan.tabs)
        or canonical([source.changes[i] for i in selected]) != canonical(plan.changes)
    ):
        raise ReviewError(REASONS["selection_changed"], reason="selection_changed")


def _prepare_backup(plan, source, reviewed, ticket_allocations, previous_ticket):
    """Compile the backup copies with names that do not collide with any visible or proposed tab."""
    sources = backup_sources(plan, reviewed.batch.unchanged)
    if not sources:
        return "", (), None, ()
    stamp = previous_ticket.backup_stamp if previous_ticket else datetime.now().strftime("%Y%m%d_%H%M%S")
    prefix = f"_BACKUP_{stamp}_"
    used = {tab_key(title) for title in reviewed.batch.names.values()}
    used.update(tab_key(name) for name in plan.tabs)
    used.update(tab_key(name) for name in source.tabs)
    used.update(tab_key(name) for name, _ in ticket_allocations)
    for item in source.changes:
        if isinstance(item.get("sheet"), str):
            used.add(tab_key(item["sheet"]))
        if isinstance(item.get("title"), str):
            used.add(tab_key(item["title"]))
    copies = [
        dict(
            op="duplicate",
            source=key,
            hidden=True,
            sheet=_unique_backup_name(prefix, reviewed.batch.names[plan.tabs[key]], used),
        )
        for key in sources
    ]
    backup_plan = replace(plan, changes=copies, checks=[])
    batch = compile_changes(
        backup_plan, reviewed.meta, allocations=dict(previous_ticket.backups) if previous_ticket else None
    )
    backups = tuple((r["duplicateSheet"]["newSheetName"], r["duplicateSheet"]["newSheetId"]) for r in batch.requests)
    if {gid for _, gid in backups} & {gid for _, gid in ticket_allocations} or {tab_key(n) for n, _ in backups} & {
        tab_key(n) for n, _ in ticket_allocations
    }:
        raise ReviewError("バックアップと新規タブが重複します．", reason="request_invalid")
    combined_allocations = dict(ticket_allocations)
    combined_allocations.update(backups)
    check_ordered_cell_budget(plan, reviewed.meta, copies + plan.changes, allocations=combined_allocations)
    omit_unchanged(backup_plan, batch, {})
    # The copies sit after the reviewed tabs, so a duplicate placed "last" has to go behind them.
    last = {i["sheet"] for i in plan.changes if i["op"] == "duplicate" and i.get("position", "last") == "last"}
    requests = [
        {"duplicateSheet": {**body, "insertSheetIndex": body["insertSheetIndex"] + len(copies)}}
        if (body := request.get("duplicateSheet")) and body["newSheetName"] in last
        else request
        for request in reviewed.batch.requests
    ]
    payload = check_batch_budget(replace(batch, requests=batch.requests + requests))
    return stamp, backups, payload, tuple(batch.lines)


def issue(plan, reviewed, *, backup=False, previous_ticket=None):
    observed = observation(reviewed)
    source = getattr(plan, "_source_proposal", plan)
    requests = reviewed.batch.requests
    allocations = _request_allocations(requests)
    selected = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
    proposed_count = len(source.changes)
    _check_selection(source, plan, selected, proposed_count)
    ids = {**plan.tabs, **dict(allocations)}
    targets = [
        {"sheet": item["sheet"], "id": ids[item["sheet"]], "op": item["op"], "range": item.get("range")}
        for item in plan.changes
    ]
    prerequisites = [plan.tabs, plan.checks]
    render = list(review_rows(plan, reviewed.batch, reviewed.previous, reviewed.removed))
    impacts = tuple(f"{reviewed.batch.lines[number - 1]}　→　{detail}" for number, detail in reviewed.impacts)
    render.extend(ReviewRow("削除の影響　" + text, "danger") for text in impacts)
    warnings = tuple(
        name
        for name, active in (
            ("deletion_or_clear", bool(reviewed.batch.deletions)),
            ("existing_value_overwrite", bool(reviewed.batch.overwrites)),
            ("formula", reviewed.batch.formulas),
            ("rich_text_loss", bool(reviewed.batch.rich)),
        )
        if active
    )
    payload = reviewed.batch.payload
    stamp, backups, notes = "", (), ()
    if backup and requests:
        stamp, backups, backup_payload, lines = _prepare_backup(plan, source, reviewed, allocations, previous_ticket)
        if backup_payload is not None:
            payload = backup_payload
            notes = tuple(ReviewRow("変更前にバックアップ　" + line, "warn") for line in lines)
    if notes:
        render[2:2] = notes
    ref = hashlib.sha256(canonical(proposal_fields(source))).hexdigest()
    return ReviewTicket(
        ref,
        proposed_count,
        selected,
        canonical(targets),
        canonical(prerequisites),
        observed,
        tuple(render),
        warnings,
        payload,
        allocations,
        impacts,
        stamp,
        backups,
    )


def approve(ticket, origin="human", *, impact_ticket=None, append_permission=None):
    if ticket.backups and origin != "human":
        raise ReviewError("追加したバックアップには人の確認が必要です．", reason="manual_review_required")
    if origin not in ("human", "policy"):
        raise ValueError("承認元を確認してください．")
    return Approved(ticket, origin, impact_ticket, append_permission)


def _reviewed_for_validation(plan, reviewed, ticket):
    # A caller reusing the preview may have edited its mutable display rows.
    if reviewed.ticket is ticket and reviewed.batch is not None:
        batch = compile_changes(plan, reviewed.meta, allocations=dict(ticket.allocations))
        omit_unchanged(plan, batch, reviewed.previous or {})
        for name in ("dimensions", "merge_losses", "before_lines"):
            setattr(batch, name, getattr(reviewed.batch, name, {}))
        for lines in batch.merge_losses.values():
            batch.deletions.extend(lines)
        return reviewed._replace(batch=batch)
    return reviewed


def _mismatch_reason(fresh, ticket):
    if fresh.proposal_ref != ticket.proposal_ref or fresh.ordered_op_ids != ticket.ordered_op_ids:
        return "selection_changed"
    if fresh.observed != ticket.observed:
        return "observation_changed"
    if fresh.payload != ticket.payload:
        return "payload_mismatch"
    return "approval_mismatch"


def validate(approved, plan, reviewed):
    ticket = approved.ticket
    fresh = issue(
        plan, _reviewed_for_validation(plan, reviewed, ticket), backup=bool(ticket.backups), previous_ticket=ticket
    )
    if fresh != ticket:
        # Diagnose only after the full immutable-ticket comparison failed. Never
        # return differing values, sheet names, labels or raw payload bytes.
        reason = _mismatch_reason(fresh, ticket)
        raise ReviewError(REASONS[reason], reason=reason)
    return ticket.payload
