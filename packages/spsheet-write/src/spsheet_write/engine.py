"""Write authorization and idempotent application for on-demand execution."""

import hashlib
import json
import math
import re
import secrets
import sqlite3
import time
from decimal import Decimal, InvalidOperation

from spsheet_core import access, json_bytes, outcome

from . import sheet_review
from .changes import OPERATIONS, ChangePlan, ReviewError, SendRejected, approval_groups, destructive, entered
from .plan import proposal_fields
from .undo import build_undo_payload, check_undo_conflicts, rect_bounds

SOURCE_OPS = ("pivot", "pivotUpdate", "duplicate")  # operations whose "source" is a tab name


def _digest(data):
    # Released writers hashed ASCII JSON, including its default Unicode escapes.
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _operation_fields(plan):
    data = proposal_fields(plan)
    data.pop("checks", None)
    used = {item["sheet"] for item in data["changes"]}
    used.update(item["source"] for item in data["changes"] if item["op"] in SOURCE_OPS)
    data["tabs"] = {name: gid for name, gid in plan.tabs.items() if name in used}
    for item in data["changes"]:
        # No editors and an empty list send the same request, as do the same editors in another order.
        if item["op"] == "protect" and isinstance(editors := item.pop("editors", None) or [], list) and editors:
            item["editors"] = sorted(str(editor).casefold() for editor in editors)
    return data


def _plain_spelling(item):
    """The operation without defaults written out, so that a rejection also covers its other spellings."""
    item = dict(item)
    if item["op"] in ("add", "duplicate") and item.get("position") == "last":
        del item["position"]
    if item["op"] == "duplicate" and item.get("hidden") is False:
        del item["hidden"]
    if item["op"] == "conditional" and item.get("action") == "add":
        del item["action"]
    if isinstance(area := item.get("range"), str) and (one := re.fullmatch(r"([A-Z]+[1-9][0-9]*):\1", area)):
        item["range"] = one[1]
    return item


def _retarget(data, names):
    changes = []
    for item in data["changes"]:
        item = dict(item, sheet=names.get(item["sheet"], item["sheet"]))
        if item["op"] in SOURCE_OPS:
            item["source"] = names.get(item["source"], item["source"])
        changes.append(item)
    return dict(data, tabs={names.get(k, k): v for k, v in data["tabs"].items()}, changes=changes)


def fingerprint(plan):
    if not isinstance(plan, ChangePlan):
        return _digest(proposal_fields(plan))
    data = _operation_fields(plan)
    return _digest(_retarget(data, {k: f"sheet_id:{v}" for k, v in data["tabs"].items()}))


def _subset_fingerprint(data, indices):
    """Fingerprint of one whole-group subset of normalized _operation_fields data."""
    changes = [data["changes"][i] for i in indices]
    used = {item["sheet"] for item in changes}
    used.update(item["source"] for item in changes if item["op"] in SOURCE_OPS)
    subset = dict(data, tabs={name: gid for name, gid in data["tabs"].items() if name in used}, changes=changes)
    return _digest(_retarget(subset, {k: f"sheet_id:{v}" for k, v in subset["tabs"].items()}))


def _plan_stamp(plan):
    # Content stamp over everything the group/veto computation reads: book,
    # tabs, checks and the full operation dicts (nested values and explicit
    # group keys included). _prepare recomputes this hash-only stamp on every
    # call, so mutating the same plan or its dicts in place is rechecked
    # exactly as the uncached code re-read the current content.
    return _digest([plan.spreadsheet_id, plan.tabs, plan.changes, plan.checks])


class _Prepared:
    """Approval groups and veto keys for one plan content, computed once, eagerly.

    Formula analysis, group fingerprints and the normalized operation data
    are plan-closed work. _prepare runs them outside any DB transaction;
    callers then reuse the result for admission, partial selection, retry
    and the pre-send recheck, which inside its transaction only re-reads
    SQL rows. Nothing expensive is computed lazily under a lock: locked
    paths either receive this object or hit the cache _prepare validated
    by content stamp before the transaction began.
    """

    __slots__ = ("analyses", "groups", "keys", "written_keys", "fingerprint", "group_fingerprints", "stamp", "_base")

    def __init__(self, plan, stamp=None):
        self.analyses = {}
        self.groups = tuple(tuple(group) for group in approval_groups(plan, _analysis_cache=self.analyses))
        # Normalized once: full-plan fingerprint, per-operation veto keys and
        # per-group fingerprints all derive from this single representation,
        # with the same book and stable tab identity as the reservation.
        base = _operation_fields(plan)
        retargeted = _retarget(base, {k: f"sheet_id:{v}" for k, v in base["tabs"].items()})
        self.fingerprint = _digest(retargeted)
        # Rejections stored before 1.3.0 name the operation as it was written.
        self.written_keys = tuple(map(_digest, retargeted["changes"]))
        self.keys = tuple(
            written if (plain := _plain_spelling(item)) == item else _digest(plain)
            for item, written in zip(retargeted["changes"], self.written_keys, strict=True)
        )
        self.group_fingerprints = tuple(_subset_fingerprint(base, group) for group in self.groups)
        self._base = base
        self.stamp = stamp if stamp is not None else _plan_stamp(plan)


def _prepare(plan):
    stamp = _plan_stamp(plan)
    prepared = getattr(plan, "_prepared_veto", None)
    if prepared is None or prepared.stamp != stamp:
        prepared = _Prepared(plan, stamp)
        object.__setattr__(plan, "_prepared_veto", prepared)
    return prepared


def _subset_plan(plan, prepared, selected):
    """selected_plan over verified groups, without recomputing them."""
    indices = sorted(i for group, on in zip(prepared.groups, selected, strict=True) if on for i in group)
    if not indices:
        raise ReviewError("適用する変更を選んでください．", reason="request_invalid")
    subset = ChangePlan(
        plan.spreadsheet_id, plan.purpose, dict(plan.tabs), [plan.changes[i] for i in indices], plan.checks
    )
    ids = getattr(plan, "_op_ids", range(len(plan.changes)))
    object.__setattr__(subset, "_op_ids", tuple(ids[i] for i in indices))
    object.__setattr__(subset, "_source_proposal", getattr(plan, "_source_proposal", plan))
    sub = _Prepared.__new__(_Prepared)
    sub.analyses, sub.stamp = prepared.analyses, _plan_stamp(subset)
    sub._base = _operation_fields(subset)
    positions = {old: new for new, old in enumerate(indices)}
    sub.groups = tuple(
        tuple(positions[i] for i in group) for group, on in zip(prepared.groups, selected, strict=True) if on
    )
    sub.keys = tuple(prepared.keys[i] for i in indices)
    sub.written_keys = tuple(prepared.written_keys[i] for i in indices)
    sub.fingerprint = _subset_fingerprint(sub._base, tuple(range(len(indices))))
    sub.group_fingerprints = tuple(fp for fp, on in zip(prepared.group_fingerprints, selected, strict=True) if on)
    object.__setattr__(subset, "_prepared_veto", sub)
    return subset


# Only plain value/formula writes to existing tabs can be judged from a
# read-back against the pre-send values: every cell has one expected entered
# value and one observed pre-send entered value. Append positions are decided
# at send time, structural/format/name operations have fields-masked or
# shifting read-backs, and writes to a tab created in the same plan have no
# pre-send tab to observe, so those stay with the human decision.
PRE_SEND_MAX_CELLS = 5000
_PRE_SEND_KEYS = ("stringValue", "numberValue", "boolValue", "formulaValue")


def _pre_send_payload(plan, reviewed):
    """JSON text of userEnteredValue for every written cell, or None.

    ``reviewed`` is the fresh snapshot validate() just accepted, so its
    ``previous`` map is the last observation before dispatch. Any shape this
    cannot certify returns None and the send proceeds without evidence.
    """
    try:
        if not isinstance(plan, ChangePlan) or not plan.changes:
            return None
        previous = getattr(reviewed, "previous", None)
        if not isinstance(previous, dict):
            return None
        cells, seen, total = [], set(), 0
        for item in plan.changes:
            if item.get("op") != "write" or item.get("sheet") not in plan.tabs:
                return None
            gid = plan.tabs[item["sheet"]]
            rows = item.get("values")
            bounds = rect_bounds(item.get("range"))
            if (
                type(gid) is not int
                or bounds is None
                or not isinstance(rows, list)
                or not rows
                or any(not isinstance(r, list) for r in rows)
            ):
                return None
            top, left, bottom, right = bounds
            height, width = bottom - top + 1, right - left + 1
            total += height * width
            if len(rows) != height or any(len(r) != width for r in rows) or total > PRE_SEND_MAX_CELLS:
                return None
            for r in range(height):
                for c in range(width):
                    value = rows[r][c]
                    if (
                        value is not None
                        and type(value) not in (str, int, float, bool)
                        and not (isinstance(value, dict) and set(value) == {"formula"})
                    ):
                        return None
                    entered(value)  # certifies the approved value shape
                    key = (gid, top + r, left + c)
                    if key in seen:
                        return None
                    seen.add(key)
                    cell = previous.get(key, {})
                    if not isinstance(cell, dict):
                        return None
                    observed = cell.get("userEnteredValue") or {}
                    if (
                        not isinstance(observed, dict)
                        or len(observed) > 1
                        or (observed and next(iter(observed)) not in _PRE_SEND_KEYS)
                        or (
                            "numberValue" in observed
                            and (
                                type(observed["numberValue"]) not in (int, float)
                                or not math.isfinite(observed["numberValue"])
                            )
                        )
                    ):
                        return None
                    cells.append([key[0], key[1], key[2], observed])
        text = json.dumps({"v": 1, "cells": cells}, ensure_ascii=False, separators=(",", ":"))
        return text if len(text.encode("utf-8")) <= access.PRE_SEND_MAX_BYTES else None
    except Exception:
        return None


def _undo_snapshot_payload(plan, reviewed):
    """Undo payload text for one selected trial, or None when out of scope.

    Any partially excluded cell puts the whole trial out of scope: no
    snapshot is recorded, so there is nothing to undo later.
    """
    try:
        built = build_undo_payload(plan, reviewed)
    except Exception:
        return None
    if built.payload is None or built.excluded:
        return None
    return built.payload


def classify(plan, managed):
    required = set()
    manual = bool(plan.checks)
    for item in plan.changes:
        op, name = item["op"], item["sheet"]
        if destructive(item, plan.tabs):
            required.add("delete")
        if name not in plan.tabs:
            required.add("create")
        elif op == "append":
            required.add("append")
        elif op not in (
            "remove",
            "delete",
            "unname",
            "chartDelete",
            "pivotDelete",
            "bandingDelete",
            "groupDelete",
            "unprotect",
        ):
            required.add("managed" if (plan.tabs[name], name) in managed else "edit")
        if name in plan.tabs and op in ("format", "validation", "conditional", "sort"):
            manual = True
        if op == "write":
            manual |= any(isinstance(v, dict) for row in item["values"] for v in row)
        elif op not in ("add", "format", "chart", "pivot", "validation", "append", "delete", "remove", "unname"):
            manual = True
    return required, manual


# Attempt states that stopped before sending (or were refused unapplied):
# a retry or undo over them may be claimed again. Anything else — sending,
# dispatched, unknown, applied — keeps the earlier reservation shut.
_PRE_SEND_SAFE = frozenset(
    {"PREPARED", "REVIEW", "READY", "REJECTED_NOT_APPLIED", "ABORTED_PRE_SEND", "DECLINED", "NOOP"}
)
# Terminal unsent outcomes: closed with effect "none" and unable to send
# again. PREPARED/REVIEW/READY stay out: a live owner may still dispatch.
_TERMINAL_UNSENT = frozenset({"ABORTED_PRE_SEND", "DECLINED", "NOOP", "REJECTED_NOT_APPLIED"})
_APPLIED = ("APPLIED", "applied")
_UNRESOLVED_WRITE = (
    "このスプレッドシートに，結果が分からない変更が残っています．管理画面で前回の依頼と照合してください．"
)
# Operations that set a state: sending one again over its own result changes
# nothing. Only these may be re-applied, always through the review screen.
# Additions, insertions, moves and deletions would take effect twice.
REPEATABLE_OPS = frozenset(
    {
        "write",
        "note",
        "format",
        "validation",
        "textFormatRuns",
        "sort",
        "rename",
        "visibility",
        "tabColor",
        "freeze",
        "merge",
        "unmerge",
        "dimension",
        "redefine",
        "chartUpdate",
        "chartPosition",
        "pivotUpdate",
        "bandingUpdate",
        "groupUpdate",
        "spreadsheetProperties",
    }
)


def _repeatable(plan):
    return isinstance(plan, ChangePlan) and all(
        item["op"] in REPEATABLE_OPS and item["sheet"] in plan.tabs for item in plan.changes
    )


class Store(access.Store):
    """Write-side veto/group decisions. Table storage lives in access.Store."""

    def blocked_groups(self, plan, _prepared=None):
        """Return vetoed approval groups and original 1-based operation IDs."""
        if not isinstance(plan, ChangePlan):
            return []
        prepared = _prepared if _prepared is not None else _prepare(plan)
        members = {
            row[0]
            for row in self.db.execute(
                "SELECT m.member FROM write_veto_members m JOIN write_vetoes v "
                "ON v.book=m.book AND v.digest=m.digest WHERE m.book=?",
                (plan.spreadsheet_id,),
            )
        }
        if not members:
            return []
        ids = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
        return [
            (number, tuple(int(ids[i]) + 1 for i in group))
            for number, group in enumerate(prepared.groups, 1)
            if any(prepared.keys[i] in members or prepared.written_keys[i] in members for i in group)
        ]

    def without_vetoed_groups(self, plan, _prepared=None):
        prepared = _prepared if _prepared is not None else (_prepare(plan) if isinstance(plan, ChangePlan) else None)
        blocked = self.blocked_groups(plan, _prepared=prepared)
        if not blocked:
            return plan, []
        vetoed = {number for number, _ in blocked}
        selected = [i + 1 not in vetoed for i in range(len(prepared.groups))]
        denied = sorted({op for _, ops in blocked for op in ops})
        if not any(selected):
            return None, denied
        return _subset_plan(plan, prepared, selected), denied

    def reject_groups(self, plan, group_numbers):
        """Persist explicit rejection of whole dependency groups, scoped to a spreadsheet."""
        if not isinstance(plan, ChangePlan):
            raise ValueError("この変更案では変更単位の却下を利用できません．")
        prepared = _prepare(plan)
        if any(type(number) is not int or not 1 <= number <= len(prepared.groups) for number in group_numbers):
            raise ValueError("却下する変更を確認してください．")
        numbers = sorted(set(group_numbers))
        group_fingerprints = prepared.group_fingerprints
        rejected = [
            (group_fingerprints[number - 1], {prepared.keys[i] for i in prepared.groups[number - 1]})
            for number in numbers
        ]
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO write_vetoes VALUES(?,?,?)",
                [(plan.spreadsheet_id, digest, int(time.time())) for digest, _ in rejected],
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO write_veto_members VALUES(?,?,?)",
                [(plan.spreadsheet_id, digest, member) for digest, members in rejected for member in members],
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO write_veto_labels VALUES(?,?,?)",
                [
                    (
                        plan.spreadsheet_id,
                        digest,
                        "，".join(
                            f"{plan.changes[i]['sheet']}：{plan.changes[i]['op']}" for i in prepared.groups[number - 1]
                        ),
                    )
                    for (digest, _), number in zip(rejected, numbers)
                ],
            )

    def gas_vetoes(self, book, edits):
        vetoes = {digest for digest, _ in self.list_vetoes(book)}
        return [i for i, edit in enumerate(edits, 1) if _digest(["gas-edit", edit]) in vetoes]

    def reject_gas_edits(self, book, edits, numbers):
        if any(type(i) is not int or not 1 <= i <= len(edits) for i in numbers):
            raise ValueError("却下する変更を確認してください．")
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO write_vetoes VALUES(?,?,?)",
                [(book, _digest(["gas-edit", edits[i - 1]]), int(time.time())) for i in sorted(set(numbers))],
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO write_veto_labels VALUES(?,?,?)",
                [
                    (book, _digest(["gas-edit", edits[i - 1]]), f"GAS：{edits[i - 1]['file']}")
                    for i in sorted(set(numbers))
                ],
            )

    def required(self, plan):
        managed = set(self.db.execute("SELECT gid,name FROM managed WHERE book=?", (plan.spreadsheet_id,)))
        return classify(plan, managed)

    def decide(self, plan):
        actions, manual = self.required(plan)
        book = plan.spreadsheet_id
        for action in actions:
            mode = self.mode(book, action)
            if mode == "禁止":
                return "禁止"
            if mode != "許可":
                manual = True
            if action == "append":
                gids = {
                    plan.tabs[item["sheet"]]
                    for item in plan.changes
                    if item["op"] == "append" and item["sheet"] in plan.tabs
                }
                if not gids or not gids.issubset(self.append_ids(book)) or self._append_unresolved(book):
                    manual = True
        return "確認" if manual or not actions else "許可"

    def _unresolved_writes(self, book, attempt_id=""):
        """Proposals of this book's other sheet changes that were sent without a known result."""
        return {
            ref
            for (ref,) in self.db.execute(
                "SELECT proposal_ref FROM attempts WHERE book=? AND action='sheets_write' "
                "AND state IN ('DISPATCHING','UNKNOWN') AND attempt_id<>?",
                (book, attempt_id),
            )
        }

    def _append_unresolved(self, book):
        """Whether an append may have arrived unrecorded: its rows, split or joined, would have another key."""
        states = access.ATTEMPT_HISTORY["unresolved"]
        return self.db.execute(
            "SELECT 1 FROM append_attempts a JOIN attempts t ON t.attempt_id=a.attempt_id "
            f"WHERE a.book=? AND t.state IN ({','.join('?' for _ in states)}) LIMIT 1",
            (book, *states),
        ).fetchone()

    def append_history_detail(self, book, *keys):
        """(state, attempt_id, created) for the given append keys.

        ``attempt_id`` is the latest applied attempt, which the caller may
        name as the prior attempt, or the latest rejected one when nothing
        was applied; ``created`` is its creation time for display.
        """
        slots = ",".join("?" for _ in keys)
        prior = self.db.execute(
            "SELECT a.state,a.effect,r.owner_attempt,r.book,a.book,a.created FROM append_reservations r "
            f"LEFT JOIN attempts a ON a.attempt_id=r.owner_attempt WHERE r.semantic_key IN ({slots})",
            keys,
        ).fetchall()
        if any(row[3:5] != (book, book) for row in prior):
            return "unknown", None, None
        success = rejection = None
        attempts = self.db.execute(
            "SELECT t.state,t.effect,a.attempt_id,t.created FROM append_attempts a "
            "LEFT JOIN attempts t ON t.attempt_id=a.attempt_id AND t.book=a.book "
            f"WHERE a.book=? AND a.semantic_key IN ({slots}) ORDER BY a.rowid",
            (book, *keys),
        )
        for rows in ([row[:3] + row[5:] for row in prior], attempts):
            for state, effect, owner, created in rows:
                if (state, effect) == _APPLIED:
                    success = owner, created
                elif state == "REJECTED_NOT_APPLIED" and effect in ("none", ""):
                    rejection = owner, created
                else:
                    return "unknown", None, None
        if success:
            return "applied", *success
        if rejection:
            return "rejected", *rejection
        return "none", None, None

    def append_history(self, book, *keys):
        state, owner, _created = self.append_history_detail(book, *keys)
        return state, owner

    def append_latest_attempt(self, book, key):
        """(attempt_id, created, state) of the newest recorded attempt for display, or None."""
        return self.db.execute(
            "SELECT a.attempt_id,t.created,t.state FROM append_attempts a "
            "LEFT JOIN attempts t ON t.attempt_id=a.attempt_id AND t.book=a.book "
            "WHERE a.book=? AND a.semantic_key=? ORDER BY a.rowid DESC LIMIT 1",
            (book, key),
        ).fetchone()

    def _reserve_job(self, plan, book, digest, proposal_ref, status):
        """Create the attempt, owned reservation and job inside the caller's transaction."""
        attempt_id = self.create_attempt(
            book,
            attempt_action(plan),
            request_ref=outcome.request_ref.get() or "R-" + secrets.token_hex(16),
            proposal_ref=proposal_ref,
            unselected_count=operation_count(plan),
            in_transaction=True,
            proposal_file=outcome.proposal_file.get(),
        )
        original = getattr(plan, "_source_proposal", plan)
        owner_ref = proposal_ref if original is plan else fingerprint(original)
        if not self.reserve_owned(digest, attempt_id, owner_ref, selected_op_ids(plan), book=book):
            self.db.execute("DELETE FROM attempt_proposals WHERE attempt_id=?", (attempt_id,))
            self.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt_id,))
            return None
        self.db.execute(
            "INSERT INTO jobs VALUES(?,?,?,?,?)", (digest, book, int(time.time()), status, operations(plan))
        )
        return attempt_id

    def claim(self, plan, book=None):
        digest = _prepare(plan).fingerprint if isinstance(plan, ChangePlan) else fingerprint(plan)
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            # A veto-filtered subset trial reserves only its subset digest, so
            # reserving the whole digest alone would miss that claim entirely
            # once the veto is released. Any reservation recorded against the
            # original proposal blocks a fresh claim of the whole or a subset;
            # reopening it goes through claim_retry's linked-history check.
            original = fingerprint(getattr(plan, "_source_proposal", plan)) if isinstance(plan, ChangePlan) else digest
            if self.db.execute(
                "SELECT 1 FROM reservation_owners WHERE proposal_ref=? AND digest<>?", (original, digest)
            ).fetchone():
                return None
            if self._reserve_job(plan, book or plan.spreadsheet_id, digest, digest, "確認中"):
                return digest
        return None

    def _vetoed(self, plan, book=None, _prepared=None):
        if isinstance(plan, ChangePlan):
            return bool(self.blocked_groups(plan, _prepared=_prepared))
        return not book or bool(self.gas_vetoes(book, plan.edits))

    def _linked_digests(self, digest, plan=None):
        """Reservation digests sharing one original proposal with ``digest``.

        A veto-filtered trial claims only the unvetoed subset: its attempt
        and job carry the subset fingerprint, while its reservation keeps
        the original proposal fingerprint and the selected operation IDs
        (the same link ``prepare_unresolved_write`` uses for read-back
        comparison). Whole-plan and subset attempts of one proposal form a
        single identity for retry and duplicate purposes, so every linked
        attempt must be pre-send safe before any linked digest reopens, and
        an applied or unknown linked attempt keeps all of them shut.
        """
        refs = {digest}
        originals = set()
        row = self.db.execute("SELECT proposal_ref FROM reservation_owners WHERE digest=?", (digest,)).fetchone()
        if row:
            originals.add(row[0])
        if isinstance(plan, ChangePlan):
            originals.add(fingerprint(getattr(plan, "_source_proposal", plan)))
        elif plan is not None:
            originals.add(fingerprint(plan))
        for original in originals:
            refs.add(original)
            refs.update(
                found[0]
                for found in self.db.execute("SELECT digest FROM reservation_owners WHERE proposal_ref=?", (original,))
            )
        return refs

    def _retry_history_detail(self, digest, plan=None, book=None, *, applied_ok=False):
        """(retryable, reason) for duplicate guidance and the locked human retry.

        The caller holds the execution lock. A previous review left unfinished
        by an interrupted process did not cross the dispatch boundary. A human
        rejection stops retries until every rejection on the plan is released;
        that case reports ``vetoed`` instead of the generic duplicate reason.
        Plan-closed group work runs in _prepare, before any transaction here.
        ``applied_ok`` asks for a re-apply instead: at least one trial was
        applied, and settled applied trials are accepted (see claim_reapply).
        """
        owner = self.db.execute("SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)).fetchone()
        if not owner and self.db.execute("SELECT 1 FROM reservations WHERE digest=?", (digest,)).fetchone():
            return False, "already_submitted"
        linked = self._linked_digests(digest, plan)
        slots = ",".join("?" for _ in linked)
        attempts = self.db.execute(
            f"SELECT attempt_id,state,effect FROM attempts WHERE proposal_ref IN ({slots})",
            tuple(linked),
        ).fetchall()
        if not attempts or (owner and not any(identifier == owner[0] for identifier, _, _ in attempts)):
            return False, "already_submitted"
        applied = [row for row in attempts if row[1:] == _APPLIED] if applied_ok else []
        if applied_ok and not applied:
            return False, "retry_available"
        if any(
            state not in _PRE_SEND_SAFE or effect not in ("", "none")
            for _, state, effect in attempts
            if (state, effect) != _APPLIED or not applied
        ):
            return False, "already_submitted"
        statuses = self.db.execute(
            f"""SELECT status FROM jobs
                 WHERE digest IN ({slots}) OR digest IN
                   (SELECT digest FROM retry_attempts WHERE proposal_digest IN ({slots}))""",
            (*linked, *linked),
        ).fetchall()
        retryable = {
            "見送り",
            "禁止",
            "適用前に停止",
            "送信拒否",
            "候補出力前に拒否",
            "候補出力前に停止",
            "確認中",
            "再確認中",
            "変更なし",
            "未適用を確認",
        }
        if applied_ok:
            retryable |= {"自動適用", "確認して適用", "適用を確認"}
        vetoes = {"却下", "一部却下", "却下済みの変更"}  # Unsent; retryable only after the human releases them.
        if any(status in vetoes for (status,) in statuses):
            prepared = _prepare(plan) if isinstance(plan, ChangePlan) else None
            if plan is None or self._vetoed(plan, book, prepared):
                return False, "vetoed"
            retryable |= vetoes
        retryable_ok = all(status in retryable for (status,) in statuses)
        return retryable_ok, "retry_available" if retryable_ok else "already_submitted"

    def _retry_history(self, digest, plan=None, book=None):
        return self._retry_history_detail(digest, plan, book)[0]

    def _only_declined(self, plan):
        digest = _prepare(plan).fingerprint if isinstance(plan, ChangePlan) else fingerprint(plan)
        linked = self._linked_digests(digest, plan)
        slots = ",".join("?" for _ in linked)
        attempts = self.db.execute(
            f"SELECT state,effect FROM attempts WHERE proposal_ref IN ({slots})", tuple(linked)
        ).fetchall()
        return bool(attempts) and all((state, effect) == ("DECLINED", "none") for state, effect in attempts)

    def duplicate(self, plan, *, retry=False, book=None, undo_prior=None, proposed_count=None, denied_ops=None):
        """This request has no selection, no effect and no new attempt."""
        prepared = _prepare(plan) if isinstance(plan, ChangePlan) else None
        digest = prepared.fingerprint if prepared is not None else fingerprint(plan)
        if undo_prior is not None:
            _retryable, why = self._undo_history_detail(digest, undo_prior, plan, book)
        else:
            _retryable, why = self._retry_history_detail(digest, plan, book)
        review = not retry and _retryable
        if review and (keys := append_keys(plan)):
            # A numerically equivalent append may already have succeeded or be
            # unresolved even when this exact proposal failed before sending.
            history, _ = self.append_history(plan.spreadsheet_id, *keys)
            review = history in ("none", "rejected")
        if review:
            message, reason = "受付済み", "retry_available"
        elif why == "vetoed":
            message = "却下済みの変更が含まれているため，再確認できません．管理画面で却下を解除してください．"
            reason = "vetoed"
        elif retry:
            message, reason = "前回の状態を確認できないため，再確認できません", "already_submitted"
        else:
            message, reason = "受付済み", "already_submitted"
        # plan is what remains after dropping denied_ops, which are numbered in the original proposal.
        count = operation_count(plan) if proposed_count is None else proposed_count
        return outcome.Outcome(
            "duplicate",
            message,
            unselected_count=count,
            proposed_count=count,
            backend="gas" if hasattr(plan, "edits") else "sheets",
            reason=reason,
            stage="admission",
            denied_ops=denied_ops or None,
        )

    def _reserve_recovery(self, plan, book, digest, prefix):
        """Reserve a fresh attempt over an already-claimed digest.

        The caller holds BEGIN IMMEDIATE and has already validated the
        earlier history. The new attempt takes over the digest reservation
        and is recorded in ``retry_attempts``; a failed reservation must not
        transfer ownership of the earlier job.
        """
        attempt = prefix + secrets.token_hex(24)
        attempt_id = self._reserve_job(plan, book, attempt, digest, "再確認中")
        if not attempt_id:
            return None
        # The attempt row keeps ``digest`` (the subset actually tried); the
        # reservation keeps the original proposal fingerprint that
        # identifies the file, as the first claim recorded and as
        # _reserve_job recorded for the new recovery reservation above.
        # An applied trial keeps its own record of what it sent.
        original = getattr(plan, "_source_proposal", plan)
        owner_ref = digest if original is plan else fingerprint(original)
        self.db.execute(
            "UPDATE reservation_owners SET owner_attempt=?,proposal_ref=?,selected_op_ids=? WHERE digest=? "
            "AND owner_attempt NOT IN (SELECT attempt_id FROM attempts WHERE state='APPLIED' AND effect='applied')",
            (attempt_id, owner_ref, json.dumps(selected_op_ids(plan), separators=(",", ":")), digest),
        )
        self.db.execute("INSERT INTO retry_attempts VALUES(?,?,?)", (attempt, digest, int(time.time())))
        return attempt

    def claim_retry(self, plan, book=None):
        """Create a human-confirmed attempt only after a known pre-send outcome."""
        digest = _prepare(plan).fingerprint if isinstance(plan, ChangePlan) else fingerprint(plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self._retry_history(digest, plan, book):
                return None
            return self._reserve_recovery(plan, book or plan.spreadsheet_id, digest, "retry-")

    def claim_reapply(self, plan):
        """Reserve a review of content that was applied before and may have changed since.

        The caller always opens the review screen. Unresolved trials keep the
        content shut, as do operations that would take effect twice.
        """
        if not _repeatable(plan):
            return None
        digest = _prepare(plan).fingerprint
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self._retry_history_detail(digest, plan, plan.spreadsheet_id, applied_ok=True)[0]:
                return None
            return self._reserve_recovery(plan, plan.spreadsheet_id, digest, "again-")

    def _undo_prior_blocked(self, prior_attempt_id):
        """True when this prior trial already has an undo attempt that is not
        safely finished before sending (sending, dispatched, unknown or
        applied). Keyed by the undo link to the prior trial, never by the
        proposal fingerprint: a rebuilt restore plan may hash differently
        and must not slip past an unresolved earlier undo for the same prior.
        Legacy attempts from before undo links existed carry no link and
        cannot be attributed this way; the digest-scoped checks still apply.
        """
        if not isinstance(prior_attempt_id, str) or not prior_attempt_id:
            return True
        rows = self.db.execute(
            "SELECT a.state,a.effect FROM write_undo_links l "
            "JOIN attempts a ON a.attempt_id=l.undo_attempt_id "
            "WHERE l.prior_attempt_id=?",
            (prior_attempt_id,),
        ).fetchall()
        return any(state not in _PRE_SEND_SAFE or effect not in ("", "none") for state, effect in rows)

    def _undo_history_detail(self, digest, prior_attempt_id, plan=None, book=None):
        """(reclaimable, reason) for an undo whose content was already claimed.

        Content alone must not decide: the same restored values may belong
        to a different undo, or to the ordinary change that first wrote
        them. Such attempts are ignored once they are applied or ended
        before sending; an unresolved one still blocks. Attempts for this
        prior may be reclaimed only when every one stopped before sending
        or was refused unapplied, and no veto still covers the plan.
        """
        if not isinstance(prior_attempt_id, str) or not prior_attempt_id:
            return False, "already_submitted"
        if self._undo_prior_blocked(prior_attempt_id):
            # An unresolved earlier undo for this prior blocks reclaim under
            # any fingerprint, not only the digest being checked here.
            return False, "already_submitted"
        attempts = self.db.execute(
            "SELECT a.attempt_id,a.state,a.effect,l.prior_attempt_id FROM attempts a "
            "LEFT JOIN write_undo_links l ON l.undo_attempt_id=a.attempt_id "
            # A partly applied trial records the whole proposal; its reservation names this content.
            "WHERE a.proposal_ref=?1 OR a.attempt_id IN "
            "(SELECT owner_attempt FROM reservation_owners WHERE digest=?1 OR proposal_ref=?1)",
            (digest,),
        ).fetchall()
        owner = self.db.execute("SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)).fetchone()
        if owner and owner[0] not in {row[0] for row in attempts}:
            return False, "already_submitted"
        if not owner and self.db.execute("SELECT 1 FROM reservations WHERE digest=?", (digest,)).fetchone():
            # An orphan reservation with no owner row stays shut, as in a
            # normal retry; reclaiming it would not transfer ownership.
            return False, "already_submitted"
        if not attempts:
            # No attempt backs this reservation (or none exists): the normal
            # claim owns the first undo, and an orphan reservation stays shut.
            return False, "already_submitted"
        for _attempt_id, state, effect, linked_prior in attempts:
            if state in _PRE_SEND_SAFE and effect in ("", "none"):
                continue
            if linked_prior == prior_attempt_id or (state, effect) != _APPLIED:
                return False, "already_submitted"
        if plan is not None and self._vetoed(plan, book):
            return False, "vetoed"
        return True, "retry_available"

    def claim_undo_review(self, plan, prior_attempt_id, book=None):
        """Reserve a fresh undo attempt over a claimed restore plan, scoped to its prior trial.

        Mirrors ``claim_retry``: the new attempt takes over the plan digest
        reservation and is recorded in ``retry_attempts``. Returns None when
        the history is not safely reclaimable; the first undo of a plan
        uses ``claim`` instead.
        """
        if (
            not isinstance(plan, ChangePlan)
            or not plan.changes
            or not isinstance(prior_attempt_id, str)
            or not prior_attempt_id
        ):
            return None
        book = book or plan.spreadsheet_id
        if book != plan.spreadsheet_id:
            return None
        digest = _prepare(plan).fingerprint
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            allowed, _why = self._undo_history_detail(digest, prior_attempt_id, plan, book)
            if not allowed:
                return None
            return self._reserve_recovery(plan, book, digest, "undo-")

    def claim_duplicate_review(self, plan, book=None):
        """Reserve a fresh attempt for the manual screen when this append already applied or is unresolved.

        No authorization is consumed here: the person may still decline on
        screen, and permission is recorded only at submit time by
        ``authorize_duplicate_append``.
        """
        if not isinstance(plan, ChangePlan) or not plan.changes:
            return None
        book = book or plan.spreadsheet_id
        if book != plan.spreadsheet_id:
            return None
        keys = append_keys(plan)
        if not keys:
            return None
        digest = "newappend-" + secrets.token_hex(24)
        proposal_ref = _prepare(plan).fingerprint
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            history, _latest, _created = self.append_history_detail(book, *keys)
            if history not in ("applied", "unknown"):
                return None
            if not self._reserve_job(plan, book, digest, proposal_ref, "確認中"):
                return None
        return digest

    def authorize_duplicate_append(self, attempt_id, plan, prior_attempt_id, book=None):
        """Record the screen permission for one already-claimed attempt; return its append key or None.

        The row binds the prior applied attempt, this consuming attempt, the
        book and the semantic key of the exact plan shown on screen, so a
        changed proposal or selection cannot reuse the permission.
        """
        if not isinstance(plan, ChangePlan) or not plan.changes or not prior_attempt_id:
            return None
        book = book or plan.spreadsheet_id
        if book != plan.spreadsheet_id:
            return None
        keys = append_keys(plan)
        if not keys:
            return None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            attempt = self.db.execute("SELECT book,action FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if attempt != (book, attempt_action(plan)):
                return None
            history, latest, _created = self.append_history_detail(book, *keys)
            if history != "applied" or latest != prior_attempt_id:
                return None
            # A grant whose consuming attempt changed nothing holds nothing:
            # drop those rows for this prior, in this transaction, before
            # judging this grant. That covers a refusal by Sheets and a
            # review cut off by an interrupted process; start_send reads the
            # grant again under its lock, so a dropped one can never send.
            # Dispatched, unknown, history-pending and applied consumers
            # keep their grant held, so one grant still allows one send.
            slots = ",".join("?" for _ in _PRE_SEND_SAFE)
            self.db.execute(
                "DELETE FROM new_append_authorizations WHERE prior_attempt_id=? AND consumed_attempt_id<>? "
                f"AND consumed_attempt_id IN (SELECT attempt_id FROM attempts WHERE state IN ({slots}) "
                "AND effect IN ('','none'))",
                (prior_attempt_id, attempt_id, *_PRE_SEND_SAFE),
            )
            if self.db.execute(
                "SELECT 1 FROM new_append_authorizations WHERE prior_attempt_id=? OR consumed_attempt_id=?",
                (prior_attempt_id, attempt_id),
            ).fetchone():
                return None
            self.db.execute(
                "INSERT INTO new_append_authorizations VALUES(?,?,?,?,?)",
                (prior_attempt_id, attempt_id, book, keys[0], int(time.time())),
            )
        return keys[0]

    def record(self, digest, status):
        with self.db:
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))

    def attempt_for(self, digest):
        row = self.db.execute("SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)).fetchone()
        if not row:
            raise sqlite3.IntegrityError("依頼の予約所有者を確認できません．")
        return row[0]

    def close_attempt(self, digest, attempt_id, status, state):
        """Record both views atomically. Never downgrade a dispatched attempt to unsent."""
        if state == "UNKNOWN":
            expected, effect = "state='DISPATCHING'", "unknown"
        elif state == "HISTORY_PENDING":  # A private GAS candidate was placed; keep the intent.
            expected, effect = "action='gas' AND state='DISPATCHING'", "exported"
        elif state in {"DECLINED", "NOOP", "ABORTED_PRE_SEND"}:
            expected, effect = "state IN ('PREPARED','REVIEW','READY')", "none"
        else:
            raise ValueError
        try:
            with self.db:
                if not self.db.execute(
                    f"UPDATE attempts SET state=?,effect=? WHERE attempt_id=? AND {expected}",
                    (state, effect, attempt_id),
                ).rowcount:
                    raise sqlite3.DatabaseError("依頼の状態を確定できません．")
                if not self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest)).rowcount:
                    raise sqlite3.DatabaseError("受付状態を確定できません．")
                if state != "UNKNOWN":  # Unknown keeps the evidence a read-back comparison needs.
                    self.delete_pre_send_values(attempt_id)
            return True
        except sqlite3.Error as exc:
            access.record_error(exc)
            return False

    def resolve_write(self, attempt_id, current, *, applied):
        """Commit a human-verified Sheets result to history and its reservations.

        An UNKNOWN or DISPATCHING attempt settles in either direction. A
        HISTORY_PENDING Sheets attempt already recorded a known ACK or
        refusal (``mark_unrecorded``), so only the recorded direction may
        settle it -- effect "applied" as applied, effect "none" as not
        applied -- and only from the job status that recording wrote.
        The reverse direction, a mismatched job status, and every other
        action (GAS candidates, reads) change nothing.
        """
        if type(applied) is not bool or current not in ("UNKNOWN", "DISPATCHING", "HISTORY_PENDING"):
            return False
        state, effect = ("APPLIED", "applied") if applied else ("REJECTED_NOT_APPLIED", "none")
        status = "適用を確認" if applied else "未適用を確認"
        if current == "HISTORY_PENDING":
            recorded_effect = effect
            expected_status = "適用済み・履歴未確定" if applied else "送信拒否・履歴未確定"
        else:
            recorded_effect = None
            expected_status = "結果未確認" if current == "UNKNOWN" else "送信中・結果未確認"
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                settling = (
                    "UPDATE attempts SET state=?,effect=?,resolution=? "
                    "WHERE attempt_id=? AND state=? AND action='sheets_write'",
                    (state, effect, "verified_applied" if applied else "verified_not_applied", attempt_id, current),
                )
                if recorded_effect is not None:
                    settling = (
                        "UPDATE attempts SET state=?,effect=?,resolution=? "
                        "WHERE attempt_id=? AND state=? AND action='sheets_write' AND effect=?",
                        (*settling[1], recorded_effect),
                    )
                if not self.db.execute(*settling).rowcount:
                    return False
                changed = self.db.execute(
                    "UPDATE jobs SET status=? WHERE status=? AND digest IN "
                    "(SELECT digest FROM reservation_owners WHERE owner_attempt=?)",
                    (status, expected_status, attempt_id),
                )
                if changed.rowcount != 1:
                    raise sqlite3.DatabaseError("受付状態を確定できません．")
                self.release_append_reservation(attempt_id)
                self.delete_pre_send_values(attempt_id)
                self._settle_undo_snapshot(attempt_id, delete_prior=applied, delete_own=not applied)
                if not applied:
                    # A retry also owns the original job. Only a partial selection has no job.
                    partial = self.db.execute(
                        "SELECT digest FROM reservation_owners WHERE owner_attempt=? "
                        "AND digest NOT IN (SELECT digest FROM jobs)",
                        (attempt_id,),
                    ).fetchall()
                    for (digest,) in partial:
                        self.release_owned_reservation(digest, attempt_id)
            return True
        except sqlite3.Error as exc:
            access.record_error(exc)
            return False

    def record_undo_link(self, prior_attempt_id, undo_attempt_id):
        """Link one undo attempt to the applied trial it restores."""
        if (
            not isinstance(prior_attempt_id, str)
            or not prior_attempt_id
            or not isinstance(undo_attempt_id, str)
            or not undo_attempt_id
        ):
            return False
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO write_undo_links VALUES(?,?,?)",
                (prior_attempt_id, undo_attempt_id, int(time.time())),
            )
        return True

    def undo_prior_for(self, attempt_id):
        """The applied trial an undo attempt restores, or None. Read-only: a screen asks on every row selection."""
        if not attempt_id:
            return None
        row = self.db.execute(
            "SELECT prior_attempt_id FROM write_undo_links WHERE undo_attempt_id=?", (attempt_id,)
        ).fetchone()
        return row[0] if row else None

    def _settle_undo_snapshot(self, attempt_id, *, delete_prior, delete_own):
        """Apply the settlement deletion rule inside the caller's transaction.

        An undo attempt deletes the prior trial's snapshot only when the
        undo itself is confirmed applied. A normal attempt deletes its own
        snapshot when a refusal or a not-applied verdict settles it; an
        applied normal trial keeps its snapshot for a later undo. A
        declined or still-unknown attempt deletes nothing.
        """
        row = self.db.execute(
            "SELECT prior_attempt_id FROM write_undo_links WHERE undo_attempt_id=?", (attempt_id,)
        ).fetchone()
        if row:
            if delete_prior:
                self.delete_undo_snapshot(row[0])
        elif delete_own:
            self.delete_undo_snapshot(attempt_id)

    def _already_sent_overlap(self, plan, prepared, attempt_id, authorized_prior, repeat=False):
        """True when an earlier sent trial already covers part of this selection.

        Two identities are rechecked under the send lock, neither of which a
        random retry/duplicate-review digest can hide: reservation owners
        recorded against the same original proposal (compared per selected
        operation), and attempts or reservations recorded under the exact
        selected fingerprint (a veto-filtered retry trial reserves only a
        random digest, so its canonical subset fingerprint otherwise looks
        free to a fresh proposal). Outcomes that stopped before sending,
        undo attempts belonging to a different prior trial, and an
        authorized append re-entry covering appends only stay allowed.
        So do settled applied trials when a person confirmed this send and
        its operations are repeatable (``repeat``), or when it is an undo of
        some other trial: an undo is bound to its prior, not to its content.
        """
        if not isinstance(plan, ChangePlan) or not plan.changes:
            return False
        current_undo = self.undo_prior_for(attempt_id)

        def superseded(candidate, state, effect):
            if current_undo is None:
                return repeat and (state, effect) == _APPLIED
            linked = self.undo_prior_for(candidate)
            return linked != current_undo and (linked is not None or (state, effect) == _APPLIED)

        # Admission may reserve every operation, while dispatch reserves only
        # the selection. As in dashboard_data, trust only the dispatch count.
        original = getattr(plan, "_source_proposal", plan)
        original_ids = set(selected_op_ids(original))
        selections = {}
        for candidate, encoded, state, effect, count in self.db.execute(
            "SELECT o.owner_attempt,o.selected_op_ids,a.state,a.effect,a.selected_count "
            "FROM reservation_owners o LEFT JOIN attempts a ON a.attempt_id=o.owner_attempt "
            "WHERE o.proposal_ref=? AND o.owner_attempt<>?",
            (fingerprint(original), attempt_id),
        ):
            if state in _PRE_SEND_SAFE and effect in ("", "none"):
                continue
            if superseded(candidate, state, effect):
                continue
            choices = selections.setdefault(candidate, set())
            try:
                ids = json.loads(encoded)
            except TypeError, ValueError:
                return True
            if not isinstance(ids, list) or any(type(i) is not str or i not in original_ids for i in ids):
                return True
            if ids and len(ids) == count == len(set(ids)):
                choices.add(frozenset(ids))

        # The append history and one-time authorization were checked above.
        # Earlier successful repeats of those appends do not veto a new permit.
        protected = {
            i
            for i, item in zip(selected_op_ids(plan), plan.changes, strict=True)
            if not authorized_prior or item["op"] != "append"
        }
        for choices in selections.values():
            if len(choices) != 1 or protected.intersection(next(iter(choices))):
                return True
        if not protected:
            return False

        # A retry may reserve a random key but still records the canonical
        # subset fingerprint in attempts. Also check partial-send reservations.
        selected = prepared.fingerprint
        for candidate, state, effect in self.db.execute(
            "SELECT attempt_id,state,effect FROM attempts WHERE proposal_ref=? AND book=? "
            "UNION ALL SELECT o.owner_attempt,a.state,a.effect FROM reservation_owners o "
            "LEFT JOIN attempts a ON a.attempt_id=o.owner_attempt WHERE o.digest=?",
            (selected, plan.spreadsheet_id, selected),
        ):
            if candidate == attempt_id or candidate in selections or superseded(candidate, state, effect):
                continue
            if state not in _PRE_SEND_SAFE or effect not in ("", "none"):
                return True
        return False

    def _applied_owner(self, digest):
        """True when the reservation belongs to a settled applied trial, which keeps it."""
        return (
            self.db.execute(
                "SELECT 1 FROM reservation_owners o JOIN attempts a ON a.attempt_id=o.owner_attempt "
                "WHERE o.digest=? AND a.state='APPLIED' AND a.effect='applied'",
                (digest,),
            ).fetchone()
            is not None
        )

    def _take_over_retry_reservation(
        self, plan, digest, selected, proposal_ref, retry_of, attempt_id, authorized_prior, op_ids
    ):
        """Transfer the selected fingerprint's reservation to a verified retry.

        The caller holds BEGIN IMMEDIATE and ``reserve_owned`` has just
        refused the selected fingerprint. Transfer is allowed only when the
        current attempt is a recorded recovery (``retry_attempts``) of this
        same original proposal, the row being claimed is that proposal's
        reservation for exactly the selected fingerprint, and its old owner
        closed terminally without effect. Applied, unknown, dispatching,
        history-pending, foreign-proposal and still-live owners keep the
        reservation shut; the common duplicate prevention is unchanged.
        """
        if not retry_of or authorized_prior is not None or retry_of not in (proposal_ref, selected):
            return False
        if self.undo_prior_for(attempt_id) is not None:
            return False
        if not self.db.execute(
            "SELECT 1 FROM retry_attempts WHERE digest=? AND proposal_digest IN (?,?,?)",
            (digest, retry_of, proposal_ref, selected),
        ).fetchone():
            return False
        row = self.db.execute(
            "SELECT owner_attempt,proposal_ref,selected_op_ids FROM reservation_owners WHERE digest=?", (selected,)
        ).fetchone()
        if row is None or row[0] == attempt_id or row[1] != proposal_ref:
            return False
        old = self.db.execute(
            "SELECT book,action,state,effect,proposal_ref FROM attempts WHERE attempt_id=?", (row[0],)
        ).fetchone()
        if old is None:
            return False
        book, action, state, effect, old_ref = old
        if book != plan.spreadsheet_id or action != attempt_action(plan) or old_ref not in (selected, proposal_ref):
            return False
        if state not in _TERMINAL_UNSENT or effect != "none":
            return False
        try:
            old_ids = json.loads(row[2])
        except TypeError, ValueError:
            return False
        original_ids = set(selected_op_ids(getattr(plan, "_source_proposal", plan)))
        if (
            not isinstance(old_ids, list)
            or not old_ids
            or any(type(item) is not str or item not in original_ids for item in old_ids)
            or len(old_ids) != len(set(old_ids))
        ):
            return False
        return bool(
            self.db.execute(
                "UPDATE reservation_owners SET owner_attempt=?,proposal_ref=?,selected_op_ids=? "
                "WHERE digest=? AND owner_attempt=? AND proposal_ref=?",
                (
                    attempt_id,
                    proposal_ref,
                    json.dumps(op_ids, ensure_ascii=False, separators=(",", ":")),
                    selected,
                    row[0],
                    proposal_ref,
                ),
            ).rowcount
        )

    def start_send(
        self,
        digest,
        plan,
        *,
        attempt_id,
        automatic=False,
        retry_of=None,
        total_count=None,
        policy_snapshot=None,
        authorized_prior=None,
        backup=False,
        pre_send_values=None,
        undo_snapshot=None,
        merge_loss=False,
        repeat=False,
    ):
        # Plan-closed work (formula analysis, groups, append keys) runs here,
        # before the transaction. Inside BEGIN IMMEDIATE only SQL rechecks run:
        # policy revisions, veto rows and reservation ownership are re-read
        # under the lock, so changes made during review still stop the send.
        prepared = _prepare(plan) if isinstance(plan, ChangePlan) else None
        selected = prepared.fingerprint if prepared is not None else fingerprint(plan)
        try:
            keys = append_keys(plan)
        except ValueError, OverflowError:
            raise ReviewError("追記値の重複照合に失敗したため適用を中止しました．", reason="request_invalid") from None
        with self.db:
            # A manager can change grants during a review or a network read.
            # Check the final selection and reserve it under the same short lock.
            self.db.execute("BEGIN IMMEDIATE")
            original = getattr(plan, "_source_proposal", plan)
            if original is not plan and self.decide(original) == "禁止":
                raise ReviewError("元の提案に禁止された操作があります．適用を中止しました．", reason="forbidden")
            if (
                automatic
                and policy_snapshot is not None
                and (
                    policy_snapshot.book != plan.spreadsheet_id
                    or self.policy_revision(plan.spreadsheet_id) != policy_snapshot.book_rev
                    or self.global_revision() != policy_snapshot.global_rev
                )
            ):
                raise ReviewError("確認中に許可設定が更新されました．自動適用を中止しました．", reason="policy_changed")
            verdict = self.decide(plan)
            # Merge losses are known only after reading the selected ranges.
            if merge_loss and (automatic or self.mode(plan.spreadsheet_id, "delete") == "禁止"):
                raise ReviewError("結合で値やメモが失われるため，適用を中止しました．", reason="forbidden")
            if backup and (automatic or self.mode(plan.spreadsheet_id, "create") == "禁止"):
                raise ReviewError("タブの作成が禁止されているため，バックアップを追加できません．", reason="forbidden")
            if verdict == "禁止" or (automatic and verdict != "許可"):
                raise ReviewError(
                    "許可が変更されたか期限が切れました．適用を中止しました．",
                    reason="forbidden" if verdict == "禁止" else "policy_changed",
                )
            if self.blocked_groups(plan, _prepared=prepared):
                raise ReviewError("却下された変更が含まれているため，送信を中止しました．", reason="vetoed")
            proposal_ref = prepared.fingerprint if original is plan and prepared is not None else fingerprint(original)
            op_ids = selected_op_ids(plan)
            append_key = keys[0] if keys else None
            if append_key is not None:
                history, owner = self.append_history(plan.spreadsheet_id, *keys)
                if authorized_prior is not None:
                    authorization = self.db.execute(
                        "SELECT 1 FROM new_append_authorizations WHERE prior_attempt_id=? "
                        "AND consumed_attempt_id=? AND book=? AND semantic_key=?",
                        (authorized_prior, attempt_id, plan.spreadsheet_id, append_key),
                    ).fetchone()
                    if not authorization or history != "applied" or owner != authorized_prior:
                        raise ReviewError("追記の再入力承認と対象が一致しません．", reason="approval_mismatch")
                elif history != "none" and (automatic or history != "rejected"):
                    raise ReviewError(
                        "同一の追記または処理中の予約があります．履歴を照合してください．", reason="already_submitted"
                    )
            elif authorized_prior is not None:
                raise ReviewError("承認対象に追記がありません．", reason="approval_mismatch")
            repeat = repeat and not automatic and _repeatable(plan)
            if self._already_sent_overlap(plan, prepared, attempt_id, authorized_prior, repeat):
                raise ReviewError(
                    "選択した変更は受付済みです．履歴とシートを確認してください．", reason="already_submitted"
                )
            if isinstance(plan, ChangePlan) and self._unresolved_writes(plan.spreadsheet_id, attempt_id):
                raise ReviewError(_UNRESOLVED_WRITE, reason="unresolved_write")
            reservation_digest = (
                digest
                if authorized_prior is not None
                or (retry_of and selected == retry_of)
                or (repeat and self._applied_owner(selected))
                else selected
            )
            if not self.reserve_owned(
                reservation_digest, attempt_id, proposal_ref, op_ids, append_key=append_key, book=plan.spreadsheet_id
            ):
                # A verified retry that re-selects the exact subset an
                # earlier trial closed unsent may inherit that trial's
                # reservation in this transaction; anything else stays shut.
                if (
                    reservation_digest != selected
                    or not self._take_over_retry_reservation(
                        plan, digest, selected, proposal_ref, retry_of, attempt_id, authorized_prior, op_ids
                    )
                    or not self.reserve_owned(
                        reservation_digest,
                        attempt_id,
                        proposal_ref,
                        op_ids,
                        append_key=append_key,
                        book=plan.spreadsheet_id,
                    )
                ):
                    raise ReviewError(
                        "選択した変更は受付済みです．履歴とシートを確認してください．", reason="already_submitted"
                    )
            if (
                append_key is not None
                and not self.db.execute(
                    "INSERT INTO append_attempts VALUES(?,?,?,?)",
                    (attempt_id, plan.spreadsheet_id, append_key, int(time.time())),
                ).rowcount
            ):
                raise ReviewError("追記の依頼を記録できません．", reason="history_db")
            self.db.execute(
                "UPDATE jobs SET status=?, operations=? WHERE digest=?",
                ("送信中・結果未確認", operations(plan), digest),
            )
            if not self.db.execute(
                "UPDATE attempts SET state='DISPATCHING',selected_count=?,unselected_count=? "
                "WHERE attempt_id=? AND state='REVIEW'",
                (
                    operation_count(plan),
                    max((total_count or operation_count(plan)) - operation_count(plan), 0),
                    attempt_id,
                ),
            ).rowcount:
                raise ReviewError("依頼の状態が変わったため送信を中止しました．", reason="history_db")
            if pre_send_values is not None:
                # Evidence never blocks a send: a failed insert rolls back to
                # the savepoint and the attempt proceeds without it.
                self.db.execute("SAVEPOINT pre_send_values")
                try:
                    self.record_pre_send_values(attempt_id, plan.spreadsheet_id, pre_send_values)
                except sqlite3.Error:
                    self.db.execute("ROLLBACK TO pre_send_values")
                self.db.execute("RELEASE pre_send_values")
            if undo_snapshot is not None:
                # Same evidence rule as pre-send values: a failed save rolls
                # back to the savepoint and the send proceeds without an
                # undo record, rather than blocking an approved change.
                self.db.execute("SAVEPOINT undo_snapshot")
                try:
                    self.record_undo_snapshot(attempt_id, plan.spreadsheet_id, undo_snapshot)
                except sqlite3.Error:
                    self.db.execute("ROLLBACK TO undo_snapshot")
                self.db.execute("RELEASE undo_snapshot")

    def rejected(self, digest, plan, retry_of, attempt_id):
        """Close a send that Sheets refused. Nothing was applied, so the selection may be retried."""
        selected = fingerprint(plan)
        with self.db:
            closed = self.db.execute(
                "UPDATE jobs SET status='送信拒否' WHERE digest=? AND status='送信中・結果未確認'", (digest,)
            ).rowcount
            if not closed:
                raise sqlite3.DatabaseError("拒否された受付状態を確認できません．")
            # start_send reserved this selection itself; it raises instead when one already exists.
            if selected not in (digest, retry_of):
                self.release_owned_reservation(selected, attempt_id)
            if not self.db.execute(
                "UPDATE attempts SET state='REJECTED_NOT_APPLIED',effect='none' "
                "WHERE attempt_id=? AND state='DISPATCHING'",
                (attempt_id,),
            ).rowcount:
                raise sqlite3.DatabaseError("拒否された依頼の状態を確認できません．")
            self.release_append_reservation(attempt_id)
            self.delete_pre_send_values(attempt_id)
            self._settle_undo_snapshot(attempt_id, delete_prior=False, delete_own=True)

    def sent(self, digest, plan, reviewed, gid, status, attempt_id):
        book = plan.spreadsheet_id
        requests = json.loads(reviewed.ticket.payload)["requests"]
        with self.db:
            for req in requests:
                if "addSheet" in req:
                    props = req["addSheet"]["properties"]
                    self.db.execute(
                        "INSERT OR REPLACE INTO managed VALUES(?,?,?)", (book, props["sheetId"], props["title"])
                    )
                if "deleteSheet" in req or "title" in req.get("updateSheetProperties", {}).get("properties", {}):
                    props = req.get("deleteSheet") or req["updateSheetProperties"]["properties"]
                    self.db.execute("DELETE FROM managed WHERE book=? AND gid=?", (book, props["sheetId"]))
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))
            if not self.db.execute(
                "UPDATE attempts SET state='APPLIED',effect='applied' WHERE attempt_id=? AND state='DISPATCHING'",
                (attempt_id,),
            ).rowcount:
                raise sqlite3.DatabaseError("依頼の記録を確定できません．")
            self.release_append_reservation(attempt_id)
            self.delete_pre_send_values(attempt_id)
            self._settle_undo_snapshot(attempt_id, delete_prior=True, delete_own=False)

    def mark_unrecorded(self, digest, attempt_id, *, applied):
        """Persist a known ACK or refusal without reclassifying it as an unknown send."""
        status = "適用済み・履歴未確定" if applied else "送信拒否・履歴未確定"
        with self.db:
            if (
                applied
                and self.db.execute(
                    "SELECT 1 FROM attempts WHERE attempt_id=? AND state='APPLIED' AND effect='applied'", (attempt_id,)
                ).fetchone()
            ):
                return  # The first commit succeeded before raising.
            if not self.db.execute(
                "UPDATE attempts SET state='HISTORY_PENDING',effect=? "
                "WHERE attempt_id=? AND state IN ('DISPATCHING','HISTORY_PENDING')",
                ("applied" if applied else "none", attempt_id),
            ).rowcount:
                raise sqlite3.DatabaseError("依頼の状態を確認できません．")
            if not self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest)).rowcount:
                raise sqlite3.DatabaseError("受付記録を確認できません．")
            self.delete_pre_send_values(attempt_id)
            self._settle_undo_snapshot(attempt_id, delete_prior=applied, delete_own=not applied)


def operations(plan):
    if isinstance(plan, ChangePlan):
        return ", ".join(dict.fromkeys(OPERATIONS[item["op"]][0] for item in plan.changes))
    return "GASソースの変更"


def operation_count(plan):
    return len(plan.changes) if isinstance(plan, ChangePlan) else len(plan.edits)


def attempt_action(plan):
    return "sheets_write" if isinstance(plan, ChangePlan) else "gas"


def selected_op_ids(plan):
    if isinstance(plan, ChangePlan):
        ids = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
        return tuple(str(value) for value in ids)
    return tuple(str(number) for number in range(1, len(plan.edits) + 1))


def append_keys(plan):
    """The canonical v3 append key."""
    if not isinstance(plan, ChangePlan):
        return ()
    rows = []
    for item in plan.changes:
        if item["op"] != "append":
            continue
        gid = plan.tabs[item["sheet"]]
        for row in item["values"]:
            normalized = []
            for value in row:
                if type(value) is bool:
                    normalized.append(["bool", value])
                elif type(value) in (int, float):
                    try:
                        number = Decimal(str(value))
                    except InvalidOperation:
                        raise ValueError("追記値を予約キーへ変換できません．") from None
                    if not number.is_finite() or not math.isfinite(float(number)):
                        raise ValueError("追記値を予約キーへ変換できません．")
                    text = "0" if number.is_zero() else format(number.normalize(), "f")
                    normalized.append(["number", text])
                elif isinstance(value, str):
                    normalized.append(["string", value])
                else:
                    raise ValueError("追記値を予約キーへ変換できません．")
            rows.append([gid, normalized])
    if not rows:
        return ()

    def digest(items):
        body = json_bytes([["book", plan.spreadsheet_id], *items], separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(body).hexdigest()

    ordered = sorted(rows, key=lambda row: row[0])  # Stable within each tab.
    return ("append:v3:" + digest(ordered),)


class Session:
    """One claimed proposal. Persist permissions only after a confirmed write."""

    def __init__(
        self,
        store,
        digest,
        retry_of=None,
        attempt_id=None,
        proposal=None,
        duplicate_state=None,
        duplicate_prior=None,
        duplicate_created=None,
        undo_prior=None,
        undo_payload=None,
    ):
        self.store = store
        self.digest = digest
        self.pending = {}
        self.submitted = None
        self.recorded = False
        self.no_change = False
        self.error = None
        self.reason = None
        self.stage = "admission"
        self.approved_count = 0
        self.reviewed = None
        self.reviewed_plan = None
        self.prepared = None
        self.formula_analyses = {}
        self.review_shell = None
        self.automatic = False
        self.policy_snapshot = None
        self.retry_of = retry_of
        # Append already applied (or unresolved) for this proposal: the screen
        # may only send it after the person explicitly permits one re-entry.
        self.duplicate_state = duplicate_state
        self.duplicate_prior = duplicate_prior
        self.duplicate_created = duplicate_created
        self.authorized_prior = None
        self.authorized_key = None
        # The applied trial this session restores, when it is an undo. The
        # payload is re-read from the store at every check so an expiry or
        # a manual deletion stops the whole undo.
        self.undo_prior = undo_prior
        self.undo_payload = undo_payload
        self.rejected = None
        self.attempt_id = attempt_id
        self.total = operation_count(proposal)
        self.denied_ops = []
        self.decline_veto = False
        self.grant_result = "unchanged"
        self.remote_applied = False

    def options(self, frame, plan, reviewed, *, on_choice=None):
        from .gui import permission_options

        self.policy_snapshot = self.store.snapshot_policy(plan.spreadsheet_id)
        self.collect = permission_options(frame, plan, reviewed, self.store, on_choice=on_choice)

    def freeze(self):
        self.pending = self.collect()
        self.collect = None

    def authorize_pending_append(self, chosen):
        """Record the screen permission for *chosen* exactly as shown.

        Returns (prior_attempt_id, semantic_key) when the chosen appends are
        the applied duplicate named for this session, None when the chosen
        plan has no appends, and False when permission cannot be recorded
        (unresolved, superseded, partially selected or already consumed).
        """
        if not isinstance(chosen, ChangePlan):
            return None
        try:
            keys = append_keys(chosen)
        except ValueError, OverflowError:
            return False
        if not keys:
            return None
        prior = self.duplicate_prior
        if self.duplicate_state != "applied" or not prior:
            return False
        key = self.store.authorize_duplicate_append(self.attempt_id, chosen, prior)
        if not key:
            return False
        self.authorized_prior, self.authorized_key = prior, key
        return prior, key

    def _undo_payload_now(self):
        """The prior trial's record as stored now; stop when absent or changed."""
        payload = self.store.undo_snapshot(self.undo_prior)
        if payload is None:
            raise ReviewError(
                "取り消すための記録がありません．期限が切れたか削除された可能性があります．",
                reason="observation_changed",
            )
        if self.undo_payload is not None and payload != self.undo_payload:
            raise ReviewError(
                "取り消すための記録が変わっています．取り消しを中止してください．", reason="observation_changed"
            )
        return payload

    def undo_check(self, reviewed):
        """Stop the whole undo unless every recorded field still holds its applied value."""
        if not self.undo_prior:
            return
        check_undo_conflicts(self._undo_payload_now(), reviewed)

    def on_approval(self, approved):
        """Capture the decision before a fresh observation can fail. Not authority to send."""
        self.stage = "revalidate"
        total = self.total
        count = len(approved.ticket.ordered_op_ids)
        if not 0 < count <= total or approved.ticket.proposed_count != total:
            raise ReviewError(outcome.REASONS["selection_changed"], reason="selection_changed")
        permission = getattr(approved, "append_permission", None)
        expected = (self.authorized_prior, self.authorized_key) if self.authorized_prior is not None else None
        if permission != expected:
            raise ReviewError(outcome.REASONS["approval_mismatch"], reason="approval_mismatch")
        if self.undo_prior:
            # An undo always reaches the person; automatic approval and a
            # missing/expired/deleted record stop it here as well.
            if approved.origin != "human":
                raise ReviewError("取り消しには人の確認が必要です．", reason="manual_review_required")
            self._undo_payload_now()
            if count != total:
                raise ReviewError(outcome.REASONS["selection_changed"], reason="selection_changed")
        self.approved_count = count
        if not self.store.update_attempt_selection(self.attempt_id, count, total - count):
            raise ReviewError("依頼の選択件数を確定できません．", reason="history_db")

    def applied(self, gid):
        chosen, reviewed = self.submitted
        self.remote_applied = True
        self.store.sent(
            self.digest, chosen, reviewed, gid, "自動適用" if self.automatic else "確認して適用", self.attempt_id
        )
        self.recorded = True
        if self.pending:
            try:
                update = self.store.apply_draft(chosen.spreadsheet_id, self.pending, expected=self.policy_snapshot)
                if isinstance(update, (access.PolicyConflict, access.PolicyExpired)):
                    self.grant_result = "conflict"
                elif isinstance(update, access.PolicyUpdated):
                    self.grant_result = "saved"
            except Exception as exc:
                access.record_error(exc)
                self.grant_result = "failed"

    def before_send(self, plan, reviewed):
        if self.undo_prior:
            self.undo_check(reviewed)
        count = operation_count(plan)
        if not 0 < count <= self.total or (self.approved_count and count != self.approved_count):
            raise ReviewError(outcome.REASONS["selection_changed"], reason="selection_changed")
        self.store.start_send(
            self.digest,
            plan,
            automatic=self.automatic,
            backup=bool(reviewed.ticket.backups),
            merge_loss=any(item["op"] == "merge" for item in plan.changes) and bool(reviewed.batch.merge_losses),
            retry_of=self.retry_of,
            attempt_id=self.attempt_id,
            total_count=self.total,
            policy_snapshot=self.policy_snapshot,
            authorized_prior=self.authorized_prior,
            pre_send_values=_pre_send_payload(plan, reviewed),
            undo_snapshot=None if self.undo_prior else _undo_snapshot_payload(plan, reviewed),
            # A proposal reopened for its append sends nothing else twice.
            repeat=self.duplicate_state is None,
        )
        self.approved_count = count
        self.submitted = plan, reviewed
        self.stage = "dispatch"


def process(store, plan, connect, *, require_review=False, project=None, retry=False, undo_context=None):
    require_review = require_review or retry or undo_context is not None
    original_plan = plan
    original_count = operation_count(plan)
    plan, denied_ops = store.without_vetoed_groups(plan)
    if plan is None:
        return outcome.Outcome(
            "rejected",
            "却下済みの変更だけが含まれています．",
            reason="vetoed",
            stage="admission",
            backend="sheets",
            proposed_count=original_count,
            denied_ops=denied_ops,
        )
    if undo_context is not None and denied_ops:
        # A vetoed part must never turn an undo into a partial restore.
        return outcome.Outcome(
            "rejected",
            "却下済みの変更が含まれているため，取り消しを中止しました．",
            reason="vetoed",
            stage="admission",
            backend="sheets",
            proposed_count=original_count,
            denied_ops=denied_ops,
        )
    require_review = require_review or bool(denied_ops)
    if not retry and store._only_declined(plan):
        retry = True
        require_review = True
    # An append with the same content already applied (or still unresolved)
    # always goes to the manual screen: automatic approval never permits it,
    # and only the screen's explicit check records a one-time permission.
    duplicate_state = duplicate_prior = duplicate_created = None
    if isinstance(plan, ChangePlan):
        try:
            keys = append_keys(plan)
        except ValueError, OverflowError:
            keys = ()
        if keys:
            state, owner, created = store.append_history_detail(plan.spreadsheet_id, *keys)
            if state in ("applied", "unknown"):
                duplicate_state, duplicate_prior, duplicate_created = state, owner, created
            # Rows that were refused before, in whatever proposal, are sent only after a person confirms them.
            require_review = require_review or state == "rejected"
    require_review = require_review or duplicate_state is not None
    undo_prior_id = getattr(undo_context, "prior_attempt_id", None) if undo_context is not None else None
    if undo_prior_id is not None and store._undo_prior_blocked(undo_prior_id):
        # A rebuilt restore plan may hash differently from the earlier undo,
        # so the normal claim below cannot see it. The link to this prior
        # trial decides before any claim is attempted: an unresolved earlier
        # undo (sending, dispatched or unknown) for the same prior stays shut.
        return store.duplicate(plan, retry=retry, undo_prior=undo_prior_id)
    if isinstance(plan, ChangePlan) and (unresolved := store._unresolved_writes(plan.spreadsheet_id)):
        # Nothing is recorded, so the same proposal can be sent once the result is settled.
        if unresolved & store._linked_digests(_prepare(plan).fingerprint, plan):
            return store.duplicate(
                plan, retry=retry, undo_prior=undo_prior_id, proposed_count=original_count, denied_ops=denied_ops
            )
        return outcome.Outcome(
            "rejected",
            _UNRESOLVED_WRITE,
            reason="unresolved_write",
            stage="admission",
            backend="sheets",
            proposed_count=original_count,
            unselected_count=original_count,
            denied_ops=denied_ops or None,
        )
    reclaimed = retry
    try:
        if duplicate_state is not None:
            digest = store.claim_duplicate_review(plan)
        else:
            digest = store.claim_retry(plan) if retry else store.claim(plan)
            if not digest:
                # The content was already claimed. An undo is reclaimed only
                # when this prior trial's own history stopped before sending
                # (or was refused unapplied). An ordinary change that was
                # applied before is reopened as a new, person-confirmed
                # request. Unknown/sending/vetoed stay shut for both.
                digest = (
                    store.claim_undo_review(plan, getattr(undo_context, "prior_attempt_id", None))
                    if undo_context is not None
                    else store.claim_reapply(plan)
                )
                reclaimed = require_review = True
    except ReviewError as exc:
        return outcome.Outcome(
            "rejected",
            str(exc),
            reason=exc.reason,
            stage="admission",
            backend="sheets",
            proposed_count=operation_count(plan),
        )
    if not digest:
        return store.duplicate(
            plan,
            retry=retry,
            undo_prior=getattr(undo_context, "prior_attempt_id", None) if undo_context is not None else None,
            proposed_count=original_count,
            denied_ops=denied_ops,
        )
    attempt_id = store.attempt_for(digest)
    session = Session(
        store,
        digest,
        retry_of=(_prepare(plan).fingerprint if isinstance(plan, ChangePlan) else fingerprint(plan))
        if reclaimed
        else None,
        attempt_id=attempt_id,
        proposal=original_plan,
        duplicate_state=duplicate_state,
        duplicate_prior=duplicate_prior,
        duplicate_created=duplicate_created,
        undo_prior=getattr(undo_context, "prior_attempt_id", None),
        undo_payload=getattr(undo_context, "payload", None),
    )
    # Admission already prepared this (possibly veto-filtered) plan outside any
    # transaction; hand its analyses to the review so formulas parse once.
    session.prepared = _prepare(plan) if isinstance(plan, ChangePlan) else None
    if session.prepared is not None:
        session.formula_analyses = session.prepared.analyses

    def result(status, message, reason=None, stage=None):
        selected = session.approved_count
        denied = sorted(set(denied_ops + session.denied_ops)) or None
        if status == "declined" and denied and len(denied) < original_count:
            status = "mixed"
        if reason is not None:
            stage = stage or session.stage
            store.set_attempt_reason(attempt_id, reason, stage)
        return outcome.Outcome(
            status,
            message,
            selected_count=selected,
            unselected_count=original_count - selected,
            applied_ops=(
                [int(i) + 1 for i in selected_op_ids(session.submitted[0])] if status == "applied_subset" else None
            ),
            proposed_count=original_count,
            denied_ops=denied,
            grant_result=session.grant_result,
            attempt_id=attempt_id,
            backend="sheets",
            reason=reason,
            stage=stage,
        )

    def unsent(status, message, reason=None):
        state = {"declined": "DECLINED", "no_change": "NOOP", "rejected": "ABORTED_PRE_SEND"}[status]
        label = "適用前に停止" if status == "rejected" and message != "禁止" else message
        if store.close_attempt(digest, attempt_id, label, state):
            return result(status, message, reason)
        return result(
            "rejected" if status == "no_change" else status,
            message + "（履歴を確認してください）",
            reason or "history_db",
            "reconcile",
        )

    def applied():
        if not session.recorded:
            try:
                store.mark_unrecorded(digest, attempt_id, applied=True)
            except sqlite3.Error as exc:
                access.record_error(exc)
            if session.pending:
                session.grant_result = "failed"
            return result(
                "applied_unrecorded",
                "変更は適用済みです．履歴の確定を確認してください．",
                session.reason or "history_db",
                "reconcile",
            )
        subset = session.approved_count < original_count
        return result("applied_subset" if subset else "applied", "自動適用" if session.automatic else "確認して適用")

    def unknown(reason):
        store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN")
        return result("unknown", "結果不明", reason, "dispatch")

    if undo_context is not None:
        try:
            store.record_undo_link(undo_context.prior_attempt_id, attempt_id)
        except sqlite3.Error as exc:
            access.record_error(exc)
            return unsent("rejected", "適用前に停止", "history_db")

    def show_manual_review(http, reviewed=None):
        from .cli import review

        session.stage = "review"
        session.reviewed_plan = plan
        session.reviewed = reviewed  # Reuse the exact observation that made auto-approval ineligible.
        try:
            review(plan, http, session=session, project=project)
        finally:
            # Release Tk variables on their owning thread. Teardown is not a new verdict.
            session.collect = None
            shell, session.review_shell = session.review_shell, None
            if shell is not None:
                try:
                    shell.destroy()
                except Exception as exc:
                    access.record_error(exc)
        if session.remote_applied:
            return applied()
        if session.rejected is not None:
            raise session.rejected
        if session.submitted:
            return unknown(session.reason or "internal")
        if session.error:
            return unsent("rejected", f"適用前に停止　{session.error}", session.reason or "internal")
        if session.no_change:
            return unsent("no_change", "変更なし")
        denied = sorted(set(denied_ops + session.denied_ops))
        if 0 < len(denied) < original_count:
            return unsent("declined", "一部却下", "vetoed" if session.decline_veto else None)
        if session.decline_veto:
            return unsent("declined", "却下", "vetoed")
        return unsent("declined", "見送り")

    try:
        if any("artifact" in guard and guard["artifact"]["project"] != project for guard in plan.checks):
            raise ReviewError("照合元の案件が一致しません．", reason="request_invalid")
        session.policy_snapshot = store.snapshot_policy(plan.spreadsheet_id)
        decision = store.decide(plan)
        if decision == "禁止":
            return unsent("rejected", "禁止", "forbidden")
        session.stage = "prepare"
        http = connect()
        if not store.transition_attempt(attempt_id, "PREPARED", "REVIEW"):
            raise ReviewError("依頼の状態を確認できません．", reason="history_db")
        if decision != "許可" or require_review:
            groups = (
                session.prepared.groups
                if session.prepared is not None
                else approval_groups(plan, _analysis_cache=session.formula_analyses)
            )
            if len(groups) > 1 or any(destructive(item, plan.tabs) for item in plan.changes):
                if undo_context is not None:
                    # Conflict-check before the confirmation screen is shown.
                    pre_reviewed = sheet_review.target(http, plan)
                    session.undo_check(pre_reviewed)
                    return show_manual_review(http, pre_reviewed)
                return show_manual_review(http)
        reviewed = sheet_review.target(http, plan)
        if reviewed.title:
            try:
                store.set_book_title(plan.spreadsheet_id, reviewed.title)
            except sqlite3.Error:
                pass
        if undo_context is not None:
            session.undo_check(reviewed)
        if not reviewed.batch.requests:
            return unsent("no_change", "変更なし")
        if decision == "許可" and not require_review and duplicate_state is None:
            batch = reviewed.batch
            if not (batch.rich or batch.formulas or batch.overwrites):
                session.automatic = True
                gid = sheet_review.apply_once(
                    http,
                    plan,
                    reviewed,
                    before_send=session.before_send,
                    on_approval=session.on_approval,
                    approval_origin="policy",
                    undo_check=session.undo_check if session.undo_prior else None,
                )
                session.applied(gid)
                return applied()
        return show_manual_review(http, reviewed)
    except SendRejected as exc:
        refusal = exc
    except Exception as exc:
        if not isinstance(exc, ReviewError):
            access.record_error(exc)
        if session.remote_applied:
            session.reason = outcome.reason_for(exc)
            return applied()
        if not session.rejected:
            if session.submitted:
                return unknown(outcome.reason_for(exc))
            if isinstance(exc, ReviewError):
                return unsent("rejected", f"適用前に停止　{exc}", exc.reason)
            return unsent("rejected", "適用前に停止", outcome.reason_for(exc))
        refusal = session.rejected

    # A definite refusal is not a timeout, even if recording it subsequently fails.
    reason = outcome.http_reason(refusal.status)
    try:
        store.rejected(digest, session.submitted[0], session.retry_of, attempt_id)
    except sqlite3.Error as exc:
        access.record_error(exc)
        try:
            store.mark_unrecorded(digest, attempt_id, applied=False)
        except sqlite3.Error as pending:
            access.record_error(pending)
        return result("rejected", f"送信拒否　{refusal}（履歴の確定を確認してください）", reason, "reconcile")
    return result("rejected", f"送信拒否　{refusal}", reason, "dispatch")
