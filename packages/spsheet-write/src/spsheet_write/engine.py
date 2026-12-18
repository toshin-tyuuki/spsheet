"""Write authorization and idempotent application for on-demand execution."""
import hashlib
import json
import math
import secrets
import sqlite3
import time
from decimal import Decimal, InvalidOperation

from spsheet_core import access
from spsheet_core import outcome
from . import sheet_review
from .changes import ChangePlan, OPERATIONS, ReviewError, SendRejected, approval_groups, destructive, selected_plan
from .plan import proposal_fields


def _digest(data):
    # Released writers hashed ASCII JSON, including its default Unicode escapes.
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _operation_fields(plan):
    data = proposal_fields(plan)
    data.pop("checks", None)
    used = {item["sheet"] for item in data["changes"]}
    used.update(item["source"] for item in data["changes"] if item["op"] in ("pivot", "duplicate"))
    data["tabs"] = {name: gid for name, gid in plan.tabs.items() if name in used}
    return data


def _retarget(data, names):
    changes = []
    for item in data["changes"]:
        item = dict(item, sheet=names.get(item["sheet"], item["sheet"]))
        if item["op"] in ("pivot", "duplicate"):
            item["source"] = names.get(item["source"], item["source"])
        changes.append(item)
    return dict(data, tabs={names.get(k, k): v for k, v in data["tabs"].items()}, changes=changes)


def fingerprint(plan):
    if not isinstance(plan, ChangePlan):
        return _digest(proposal_fields(plan))
    data = _operation_fields(plan)
    return _digest(_retarget(data, {k: f"sheet_id:{v}" for k, v in data["tabs"].items()}))


def _veto_members(plan):
    # Use the same book and stable tab identity as the reservation, without the proposal's grouping.
    data = _retarget(proposal_fields(plan), {k: f"sheet_id:{v}" for k, v in plan.tabs.items()})
    return tuple(map(_digest, data["changes"]))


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
        elif op not in ("remove", "delete", "unname"):
            required.add("managed" if (plan.tabs[name], name) in managed else "edit")
        if name in plan.tabs and op in ("format", "validation", "conditional", "sort"):
            manual = True
        if op == "write":
            manual |= any(isinstance(v, dict) for row in item["values"] for v in row)
        elif op not in ("add", "format", "chart", "pivot", "validation", "append", "delete", "remove", "unname"):
            manual = True
    return required, manual


class Store(access.Store):
    def __init__(self, path):
        super().__init__(path)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS retry_attempts (
                digest TEXT PRIMARY KEY, proposal_digest TEXT NOT NULL, created INTEGER NOT NULL
            )""")
            self.db.execute("""CREATE TABLE IF NOT EXISTS write_vetoes (
                book TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL,
                PRIMARY KEY(book, digest)
            )""")

            self.db.execute("""CREATE TABLE IF NOT EXISTS write_veto_members (
                book TEXT NOT NULL, digest TEXT NOT NULL, member TEXT NOT NULL,
                PRIMARY KEY(book, digest, member)
            )""")
            # What the person rejected, shown only in the human dashboard when releasing it.
            self.db.execute("""CREATE TABLE IF NOT EXISTS write_veto_labels (
                book TEXT NOT NULL, digest TEXT NOT NULL, summary TEXT NOT NULL,
                PRIMARY KEY(book, digest)
            )""")

    def blocked_groups(self, plan):
        """Return vetoed approval groups and original 1-based operation IDs."""
        if not isinstance(plan, ChangePlan):
            return []
        groups = approval_groups(plan)
        vetoed = {row[0] for row in self.db.execute(
            "SELECT digest FROM write_vetoes WHERE book=?", (plan.spreadsheet_id,))}
        if not vetoed:
            return []
        members = {row[0] for row in self.db.execute(
            "SELECT m.member FROM write_veto_members m JOIN write_vetoes v "
            "ON v.book=m.book AND v.digest=m.digest WHERE m.book=?", (plan.spreadsheet_id,))}
        keys = _veto_members(plan)
        ids = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
        return [(number, tuple(int(ids[i]) + 1 for i in group))
                for number, group in enumerate(groups, 1)
                if any(keys[i] in members for i in group)
                or fingerprint(selected_plan(plan, groups, [j == number - 1 for j in range(len(groups))])) in vetoed]

    def without_vetoed_groups(self, plan):
        blocked = self.blocked_groups(plan)
        if not blocked:
            return plan, []
        groups = approval_groups(plan)
        vetoed = {number for number, _ in blocked}
        selected = [i + 1 not in vetoed for i in range(len(groups))]
        denied = sorted({op for _, ops in blocked for op in ops})
        if not any(selected):
            return None, denied
        return selected_plan(plan, groups, selected), denied

    def reject_groups(self, plan, group_numbers):
        """Persist explicit rejection of whole dependency groups, scoped to a spreadsheet."""
        if not isinstance(plan, ChangePlan):
            raise ValueError("この変更案では変更単位の却下を利用できません．")
        groups = approval_groups(plan)
        if any(type(number) is not int or not 1 <= number <= len(groups) for number in group_numbers):
            raise ValueError("却下する変更を確認してください．")
        keys = _veto_members(plan)
        rejected = [
            (fingerprint(selected_plan(plan, groups, [i == number - 1 for i in range(len(groups))])),
             {keys[i] for i in groups[number - 1]})
            for number in sorted(set(group_numbers))
        ]
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO write_vetoes VALUES(?,?,?)",
                                [(plan.spreadsheet_id, digest, int(time.time())) for digest, _ in rejected])
            self.db.executemany("INSERT OR IGNORE INTO write_veto_members VALUES(?,?,?)",
                                [(plan.spreadsheet_id, digest, member)
                                 for digest, members in rejected for member in members])
            self.db.executemany("INSERT OR IGNORE INTO write_veto_labels VALUES(?,?,?)",
                                [(plan.spreadsheet_id, digest,
                                  "，".join(f"{plan.changes[i]['sheet']}：{plan.changes[i]['op']}"
                                           for i in groups[number - 1]))
                                 for (digest, _), number in zip(rejected, sorted(set(group_numbers)))])

    def restore_groups(self, plan, group_numbers):
        """Remove explicit group rejections without sending the change."""
        if not isinstance(plan, ChangePlan):
            raise ValueError("この変更案では変更単位の却下を利用できません．")
        groups = approval_groups(plan)
        if any(type(number) is not int or not 1 <= number <= len(groups) for number in group_numbers):
            raise ValueError("解除する変更を確認してください．")
        digests = [fingerprint(selected_plan(plan, groups, [i == number - 1 for i in range(len(groups))]))
                   for number in sorted(set(group_numbers))]
        keys = [(plan.spreadsheet_id, digest) for digest in digests]
        with self.db:
            self.db.executemany("DELETE FROM write_veto_labels WHERE book=? AND digest=?", keys)
            self.db.executemany("DELETE FROM write_veto_members WHERE book=? AND digest=?", keys)
            self.db.executemany("DELETE FROM write_vetoes WHERE book=? AND digest=?", keys)

    def list_vetoes(self, book):
        """Return opaque rejection identifiers and timestamps for the human dashboard."""
        return self.db.execute("SELECT digest,created FROM write_vetoes WHERE book=? "
                               "ORDER BY created DESC,digest", (book,)).fetchall()

    def restore_veto(self, book, digest):
        """Release exactly the chosen rejection, without sending any operation."""
        with self.db:
            self.db.execute("DELETE FROM write_veto_labels WHERE book=? AND digest=?", (book, digest))
            self.db.execute("DELETE FROM write_veto_members WHERE book=? AND digest=?", (book, digest))
            return bool(self.db.execute("DELETE FROM write_vetoes WHERE book=? AND digest=?",
                                        (book, digest)).rowcount)

    def gas_vetoes(self, book, edits):
        vetoes = {digest for digest, _ in self.list_vetoes(book)}
        return [i for i, edit in enumerate(edits, 1) if _digest(["gas-edit", edit]) in vetoes]

    def reject_gas_edits(self, book, edits, numbers):
        if any(type(i) is not int or not 1 <= i <= len(edits) for i in numbers):
            raise ValueError("却下する変更を確認してください．")
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO write_vetoes VALUES(?,?,?)",
                                [(book, _digest(["gas-edit", edits[i - 1]]), int(time.time()))
                                 for i in sorted(set(numbers))])
            self.db.executemany("INSERT OR IGNORE INTO write_veto_labels VALUES(?,?,?)",
                                [(book, _digest(["gas-edit", edits[i - 1]]), f"GAS：{edits[i - 1]['file']}")
                                 for i in sorted(set(numbers))])

    def veto_labels(self, book):
        return dict(self.db.execute("SELECT digest,summary FROM write_veto_labels WHERE book=?", (book,)))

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
                gids = {plan.tabs[item["sheet"]] for item in plan.changes if item["op"] == "append" and item["sheet"] in plan.tabs}
                if not gids or not gids.issubset(self.append_ids(book)):
                    manual = True
        return "確認" if manual or not actions else "許可"

    def legacy_append_review(self, plan):
        gids = {plan.tabs[item["sheet"]] for item in plan.changes if item["op"] == "append"}
        if len(gids) < 2:
            return False
        # v2 stores no tab list. Only a single selected operation rules out multiple tabs.
        rows = self.db.execute("""
            SELECT DISTINCT t.state,t.effect FROM (
                SELECT attempt_id FROM append_attempts WHERE book=?1 AND semantic_key GLOB 'append:v2:*'
                UNION ALL
                SELECT owner_attempt FROM append_reservations WHERE book=?1 AND semantic_key GLOB 'append:v2:*'
            ) a LEFT JOIN attempts t ON t.attempt_id=a.attempt_id AND t.book=?1
            WHERE t.selected_count IS NOT 1
        """, (plan.spreadsheet_id,))
        review = False
        for state, effect in rows:
            if (state, effect) == ("APPLIED", "applied"):
                review = True
            elif state != "REJECTED_NOT_APPLIED" or effect not in ("none", ""):
                raise ReviewError("旧版の追記結果が未確認です．履歴と各タブの末尾を照合してください．",
                                  reason="already_submitted")
        return review

    def append_history(self, book, *keys):
        slots = ",".join("?" for _ in keys)
        prior = self.db.execute(
            "SELECT a.state,a.effect,r.owner_attempt,r.book,a.book FROM append_reservations r "
            f"LEFT JOIN attempts a ON a.attempt_id=r.owner_attempt WHERE r.semantic_key IN ({slots})", keys,
        ).fetchall()
        if any(row[3:] != (book, book) for row in prior):
            return "unknown", None
        success = rejection = None
        last = None
        attempts = self.db.execute(
            "SELECT t.state,t.effect,a.attempt_id FROM append_attempts a "
            "LEFT JOIN attempts t ON t.attempt_id=a.attempt_id AND t.book=a.book "
            f"WHERE a.book=? AND a.semantic_key IN ({slots}) ORDER BY a.rowid", (book, *keys),
        )
        for rows in ([row[:3] for row in prior], attempts):
            for state, effect, owner in rows:
                if (state, effect) == ("APPLIED", "applied"):
                    success, last = owner, "applied"
                elif state == "REJECTED_NOT_APPLIED" and effect in ("none", ""):
                    rejection, last = owner, "rejected"
                else:
                    return "unknown", None
        if success:
            return "applied", None if last == "rejected" else success
        return ("rejected", rejection) if rejection else ("none", None)

    def _reserve_job(self, plan, book, digest, proposal_ref, status):
        """Create the attempt, owned reservation and job inside the caller's transaction."""
        attempt_id = self.create_attempt(
            book, attempt_action(plan), request_ref=outcome.request_ref.get() or "R-" + secrets.token_hex(16),
            proposal_ref=proposal_ref, unselected_count=operation_count(plan), in_transaction=True,
        )
        original = getattr(plan, "_source_proposal", plan)
        owner_ref = proposal_ref if original is plan else fingerprint(original)
        if not self.reserve_owned(digest, attempt_id, owner_ref, selected_op_ids(plan), book=book):
            self.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt_id,))
            return None
        self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                        (digest, book, int(time.time()), status, operations(plan)))
        return attempt_id

    def claim(self, plan, book=None):
        digest = fingerprint(plan)
        with self.db:
            if not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            if self._reserve_job(plan, book or plan.spreadsheet_id, digest, digest, "確認中"):
                return digest
        return None

    def _vetoed(self, plan, book=None):
        if isinstance(plan, ChangePlan):
            return bool(self.blocked_groups(plan))
        return not book or bool(self.gas_vetoes(book, plan.edits))

    def _retry_history(self, digest, plan=None, book=None):
        """Read-only decision shared by duplicate guidance and the locked human retry.

        The caller holds the execution lock. A previous review left unfinished
        by an interrupted process did not cross the dispatch boundary. A human
        rejection stops retries until every rejection on the plan is released.
        """
        owner = self.db.execute(
            "SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)
        ).fetchone()
        if not owner and self.db.execute("SELECT 1 FROM reservations WHERE digest=?", (digest,)).fetchone():
            return False
        attempts = self.db.execute(
            "SELECT attempt_id,state,effect FROM attempts WHERE proposal_ref=?", (digest,),
        ).fetchall()
        if not attempts or (owner and not any(identifier == owner[0] for identifier, _, _ in attempts)):
            return False
        safe = {"PREPARED", "REVIEW", "READY", "REJECTED_NOT_APPLIED",
                "ABORTED_PRE_SEND", "DECLINED", "NOOP"}
        if any(state not in safe or effect not in ("", "none") for _, state, effect in attempts):
            return False
        statuses = self.db.execute(
            """SELECT status FROM jobs
               WHERE digest=? OR digest IN
                 (SELECT digest FROM retry_attempts WHERE proposal_digest=?)""",
            (digest, digest)
        ).fetchall()
        retryable = {"見送り", "禁止", "適用前に停止", "送信拒否", "候補出力前に拒否", "候補出力前に停止",
                     "確認中", "再確認中", "変更なし", "未適用を確認"}
        vetoes = {"却下", "却下済みの変更"}  # Unsent; retryable only after the human releases them.
        if any(status in vetoes for status, in statuses):
            if plan is None or self._vetoed(plan, book):
                return False
            retryable |= vetoes
        return all(status in retryable for status, in statuses)

    def _only_declined(self, plan):
        digest = fingerprint(plan)
        attempts = self.db.execute(
            "SELECT state,effect FROM attempts WHERE proposal_ref=?", (digest,)
        ).fetchall()
        return bool(attempts) and all((state, effect) == ("DECLINED", "none") for state, effect in attempts)

    def duplicate(self, plan, *, retry=False, new_append_after=None, book=None):
        """This request has no selection, no effect and no new attempt."""
        digest = fingerprint(plan)
        review = not retry and new_append_after is None and self._retry_history(digest, plan, book)
        if review and (keys := append_keys(plan)):
            # A numerically equivalent append may already have succeeded or be
            # unresolved even when this exact proposal failed before sending.
            history, _ = self.append_history(plan.spreadsheet_id, *keys)
            review = history in ("none", "rejected")
        message = ("指定した適用済み追記を確認できないか，すでに使用済みです"
                   if new_append_after is not None else
                   "前回の状態を確認できないため，再確認できません" if retry else "受付済み")
        count = operation_count(plan)
        return outcome.Outcome("duplicate", message, unselected_count=count, proposed_count=count,
                               backend="gas" if hasattr(plan, "edits") else "sheets",
                               reason="retry_available" if review else "already_submitted", stage="admission")

    def claim_retry(self, plan, book=None):
        """Create a human-confirmed attempt only after a known pre-send outcome."""
        digest = fingerprint(plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self._retry_history(digest, plan, book):
                return None
            attempt = "retry-" + secrets.token_hex(24)
            attempt_id = self._reserve_job(plan, book or plan.spreadsheet_id, attempt, digest, "再確認中")
            if not attempt_id:
                return None
            # A failed reservation must not transfer ownership of the earlier job.
            self.db.execute(
                "UPDATE reservation_owners SET owner_attempt=?,proposal_ref=?,selected_op_ids=? WHERE digest=?",
                (attempt_id, digest, json.dumps(selected_op_ids(plan), separators=(",", ":")), digest),
            )
            self.db.execute("INSERT INTO retry_attempts VALUES(?,?,?)",
                            (attempt, digest, int(time.time())))
        return attempt

    def claim_new_append(self, plan, prior_attempt_id, book=None):
        """Consume one applied append attempt to authorize a deliberate identical re-entry."""
        if not isinstance(plan, ChangePlan) or not plan.changes or any(
                item["op"] != "append" for item in plan.changes):
            return None
        book = book or plan.spreadsheet_id
        if book != plan.spreadsheet_id:
            return None
        keys = append_keys(plan)
        if not keys:
            return None
        digest = "newappend-" + secrets.token_hex(24)
        proposal_ref = fingerprint(plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.legacy_append_review(plan)  # Stop before consuming authorization if unresolved.
            history, latest = self.append_history(book, *keys)
            if history != "applied" or not latest or latest != prior_attempt_id:
                return None
            if self.db.execute("SELECT 1 FROM new_append_authorizations WHERE prior_attempt_id=?",
                               (prior_attempt_id,)).fetchone():
                return None
            attempt_id = self._reserve_job(plan, book, digest, proposal_ref, "再入力の確認中")
            if not attempt_id:
                return None
            self.db.execute("INSERT INTO new_append_authorizations VALUES(?,?,?,?,?)",
                            (prior_attempt_id, attempt_id, book, keys[0], int(time.time())))
        return digest

    def record(self, digest, status):
        with self.db:
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))

    def attempt_for(self, digest):
        row = self.db.execute("SELECT owner_attempt FROM reservation_owners WHERE digest=?",
                              (digest,)).fetchone()
        if not row:
            raise sqlite3.IntegrityError("試行の予約所有者を確認できません．")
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
                        (state, effect, attempt_id)).rowcount:
                    raise sqlite3.DatabaseError("試行状態を確定できません．")
                if not self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest)).rowcount:
                    raise sqlite3.DatabaseError("受付状態を確定できません．")
            return True
        except sqlite3.Error as exc:
            access.record_error(exc)
            return False

    def resolve_write(self, attempt_id, current, *, applied):
        """Commit a human-verified Sheets result to history and its reservations."""
        if type(applied) is not bool or current not in ("UNKNOWN", "DISPATCHING"):
            return False
        state, effect = (("APPLIED", "applied") if applied
                         else ("REJECTED_NOT_APPLIED", "none"))
        status = "適用を確認" if applied else "未適用を確認"
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if not self.db.execute(
                        "UPDATE attempts SET state=?,effect=?,resolution=? "
                        "WHERE attempt_id=? AND state=? AND action='sheets_write'",
                        (state, effect, "verified_applied" if applied else "verified_not_applied",
                         attempt_id, current)).rowcount:
                    return False
                changed = self.db.execute(
                    "UPDATE jobs SET status=? WHERE status=? AND digest IN "
                    "(SELECT digest FROM reservation_owners WHERE owner_attempt=?)",
                    (status, "結果未確認" if current == "UNKNOWN" else "送信中・結果未確認", attempt_id))
                if changed.rowcount != 1:
                    raise sqlite3.DatabaseError("受付状態を確定できません．")
                self.release_append_reservation(attempt_id)
                if not applied:
                    # A retry also owns the original job. Only a partial selection has no job.
                    partial = self.db.execute(
                        "SELECT digest FROM reservation_owners WHERE owner_attempt=? "
                        "AND digest NOT IN (SELECT digest FROM jobs)", (attempt_id,)).fetchall()
                    for digest, in partial:
                        self.release_owned_reservation(digest, attempt_id)
            return True
        except sqlite3.Error as exc:
            access.record_error(exc)
            return False

    def start_send(self, digest, plan, *, attempt_id, automatic=False, retry_of=None,
                   total_count=None, policy_snapshot=None, new_append_after=None, backup=False):
        selected = fingerprint(plan)
        with self.db:
            # A manager can change grants during a review or a network read.
            # Check the final selection and reserve it under the same short lock.
            self.db.execute("BEGIN IMMEDIATE")
            original = getattr(plan, "_source_proposal", plan)
            if original is not plan and self.decide(original) == "禁止":
                raise ReviewError("元の提案に禁止された操作があります．適用を中止しました．", reason="forbidden")
            if automatic and policy_snapshot is not None and (
                policy_snapshot.book != plan.spreadsheet_id
                or self.policy_revision(plan.spreadsheet_id) != policy_snapshot.book_rev
                or self.global_revision() != policy_snapshot.global_rev
            ):
                raise ReviewError("確認中に許可設定が更新されました．自動適用を中止しました．", reason="policy_changed")
            verdict = self.decide(plan)
            if backup and (automatic or self.mode(plan.spreadsheet_id, "create") == "禁止"):
                raise ReviewError("タブの作成が禁止されているため，バックアップを追加できません．", reason="forbidden")
            if verdict == "禁止" or (automatic and verdict != "許可"):
                raise ReviewError("許可が変更されたか期限が切れました．適用を中止しました．",
                                  reason="forbidden" if verdict == "禁止" else "policy_changed")
            if self.blocked_groups(plan):
                raise ReviewError("却下された変更が含まれているため，送信を中止しました．", reason="vetoed")
            proposal_ref = fingerprint(original)
            op_ids = selected_op_ids(plan)
            try:
                keys = append_keys(plan)
            except (ValueError, OverflowError):
                raise ReviewError("追記値の重複照合に失敗したため適用を中止しました．", reason="request_invalid") from None
            append_key = keys[0] if keys else None
            if append_key is not None:
                if self.legacy_append_review(plan) and automatic:
                    raise ReviewError("旧版の追記履歴を確認してください．", reason="already_submitted")
                history, owner = self.append_history(plan.spreadsheet_id, *keys)
                if new_append_after is not None:
                    authorization = self.db.execute(
                        "SELECT 1 FROM new_append_authorizations WHERE prior_attempt_id=? "
                        "AND consumed_attempt_id=? AND book=? AND semantic_key=?",
                        (new_append_after, attempt_id, plan.spreadsheet_id, append_key),
                    ).fetchone()
                    if not authorization or history != "applied" or owner != new_append_after:
                        raise ReviewError("追記の再入力承認と対象が一致しません．", reason="approval_mismatch")
                elif history != "none" and not (retry_of and history == "rejected"):
                    raise ReviewError("同一の追記または未確定の予約があります．履歴を照合してください．", reason="already_submitted")
            elif new_append_after is not None:
                raise ReviewError("承認対象に追記がありません．", reason="approval_mismatch")
            reservation_digest = (digest if new_append_after is not None
                                  or (retry_of and selected == retry_of) else selected)
            if not self.reserve_owned(reservation_digest, attempt_id, proposal_ref, op_ids,
                                      append_key=append_key, book=plan.spreadsheet_id):
                raise ReviewError("選択した変更は受付済みです．履歴とシートを確認してください．", reason="already_submitted")
            if append_key is not None and not self.db.execute(
                    "INSERT INTO append_attempts VALUES(?,?,?,?)",
                    (attempt_id, plan.spreadsheet_id, append_key, int(time.time())),
            ).rowcount:
                raise ReviewError("追記試行を記録できません．", reason="history_db")
            self.db.execute("UPDATE jobs SET status=?, operations=? WHERE digest=?",
                            ("送信中・結果未確認", operations(plan), digest))
            if not self.db.execute(
                    "UPDATE attempts SET state='DISPATCHING',selected_count=?,unselected_count=? "
                    "WHERE attempt_id=? AND state='REVIEW'",
                    (operation_count(plan), max((total_count or operation_count(plan))-operation_count(plan), 0),
                     attempt_id)).rowcount:
                raise ReviewError("試行状態が変わったため送信を中止しました．", reason="history_db")

    def rejected(self, digest, plan, retry_of, attempt_id):
        """Close a send that Sheets refused. Nothing was applied, so the selection may be retried."""
        selected = fingerprint(plan)
        with self.db:
            closed = self.db.execute(
                "UPDATE jobs SET status='送信拒否' WHERE digest=? AND status='送信中・結果未確認'",
                (digest,)).rowcount
            if not closed:
                raise sqlite3.DatabaseError("拒否された受付状態を確認できません．")
            # start_send reserved this selection itself; it raises instead when one already exists.
            if selected not in (digest, retry_of):
                self.release_owned_reservation(selected, attempt_id)
            if not self.db.execute(
                    "UPDATE attempts SET state='REJECTED_NOT_APPLIED',effect='none' "
                    "WHERE attempt_id=? AND state='DISPATCHING'", (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("拒否された試行状態を確認できません．")
            self.release_append_reservation(attempt_id)

    def sent(self, digest, plan, reviewed, gid, status, attempt_id):
        book = plan.spreadsheet_id
        requests = json.loads(reviewed.ticket.payload)["requests"]
        with self.db:
            for req in requests:
                if "addSheet" in req:
                    props = req["addSheet"]["properties"]
                    self.db.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)",
                                    (book, props["sheetId"], props["title"]))
                if "deleteSheet" in req or "title" in req.get("updateSheetProperties", {}).get("properties", {}):
                    props = req.get("deleteSheet") or req["updateSheetProperties"]["properties"]
                    self.db.execute("DELETE FROM managed WHERE book=? AND gid=?", (book, props["sheetId"]))
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))
            if not self.db.execute(
                    "UPDATE attempts SET state='APPLIED',effect='applied' WHERE attempt_id=? AND state='DISPATCHING'",
                    (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("試行履歴を確定できません．")
            self.release_append_reservation(attempt_id)

    def mark_unrecorded(self, digest, attempt_id, *, applied):
        """Persist a known ACK or refusal without reclassifying it as an unknown send."""
        status = "適用済み・履歴未確定" if applied else "送信拒否・履歴未確定"
        with self.db:
            if applied and self.db.execute(
                    "SELECT 1 FROM attempts WHERE attempt_id=? AND state='APPLIED' AND effect='applied'",
                    (attempt_id,)).fetchone():
                return  # The first commit succeeded before raising.
            if not self.db.execute(
                    "UPDATE attempts SET state='HISTORY_PENDING',effect=? "
                    "WHERE attempt_id=? AND state IN ('DISPATCHING','HISTORY_PENDING')",
                    ("applied" if applied else "none", attempt_id)).rowcount:
                raise sqlite3.DatabaseError("試行状態を確認できません．")
            if not self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest)).rowcount:
                raise sqlite3.DatabaseError("受付記録を確認できません．")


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
    """Write the first key. Also recognize v2 in submitted and canonical order."""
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
        body = json.dumps([["book", plan.spreadsheet_id], *items], ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
        return hashlib.sha256(body).hexdigest()

    ordered = sorted(rows, key=lambda row: row[0])  # Stable within each tab.
    canonical = digest(ordered)
    keys = ("append:v3:" + canonical, "append:v2:" + canonical)
    return keys if ordered == rows else (*keys, "append:v2:" + digest(rows))


class Session:
    """One claimed proposal. Persist permissions only after a confirmed write."""
    def __init__(self, store, digest, retry_of=None, attempt_id=None, proposal=None,
                 new_append_after=None):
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
        self.formula_analyses = {}
        self.review_shell = None
        self.automatic = False
        self.policy_snapshot = None
        self.retry_of = retry_of
        self.new_append_after = new_append_after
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

    def on_approval(self, approved):
        """Capture the decision before a fresh observation can fail. Not authority to send."""
        self.stage = "revalidate"
        total = self.total
        count = len(approved.ticket.ordered_op_ids)
        if not 0 < count <= total or approved.ticket.proposed_count != total:
            raise ReviewError(outcome.REASONS["selection_changed"], reason="selection_changed")
        self.approved_count = count
        if not self.store.update_attempt_selection(self.attempt_id, count, total - count):
            raise ReviewError("試行の選択件数を確定できません．", reason="history_db")

    def applied(self, gid):
        chosen, reviewed = self.submitted
        self.remote_applied = True
        self.store.sent(self.digest, chosen, reviewed, gid,
                        "自動適用" if self.automatic else "確認して適用", self.attempt_id)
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
        count = operation_count(plan)
        if not 0 < count <= self.total or (self.approved_count and count != self.approved_count):
            raise ReviewError(outcome.REASONS["selection_changed"], reason="selection_changed")
        self.store.start_send(self.digest, plan, automatic=self.automatic,
                              backup=bool(reviewed.ticket.backups),
                              retry_of=self.retry_of, attempt_id=self.attempt_id,
                              total_count=self.total, policy_snapshot=self.policy_snapshot,
                              new_append_after=self.new_append_after)
        self.approved_count = count
        self.submitted = plan, reviewed
        self.stage = "dispatch"


def process(store, plan, connect, *, require_review=False, project=None, retry=False,
            new_append_after=None):
    if retry and new_append_after is not None:
        return outcome.Outcome("invalid", "再確認と追記の再入力は同時に指定できません．")
    require_review = require_review or retry or new_append_after is not None
    original_plan = plan
    original_count = operation_count(plan)
    plan, denied_ops = store.without_vetoed_groups(plan)
    if plan is None:
        return outcome.Outcome("rejected", "却下済みの変更だけが含まれています．",
                               reason="vetoed", stage="admission", backend="sheets",
                               proposed_count=original_count, denied_ops=denied_ops)
    require_review = require_review or bool(denied_ops)
    if not retry and store._only_declined(plan):
        retry = True
        require_review = True
    try:
        if new_append_after is not None:
            digest = store.claim_new_append(plan, new_append_after)
        else:
            digest = store.claim_retry(plan) if retry else store.claim(plan)
    except ReviewError as exc:
        return outcome.Outcome("rejected", str(exc), reason=exc.reason, stage="admission",
                               backend="sheets", proposed_count=operation_count(plan))
    if not digest:
        return store.duplicate(plan, retry=retry, new_append_after=new_append_after)
    attempt_id = store.attempt_for(digest)
    session = Session(store, digest, retry_of=fingerprint(plan) if retry else None,
                      attempt_id=attempt_id, proposal=original_plan, new_append_after=new_append_after)
    total = session.total

    def result(status, message, reason=None, stage=None):
        selected = session.approved_count
        denied = sorted(set(denied_ops + session.denied_ops)) or None
        if status == "declined" and denied and len(denied) < original_count:
            status = "mixed"
        if reason is not None:
            stage = stage or session.stage
            store.set_attempt_reason(attempt_id, reason, stage)
        return outcome.Outcome(status, message, selected_count=selected, unselected_count=original_count - selected,
                               applied_ops=([int(i) + 1 for i in selected_op_ids(session.submitted[0])]
                                            if status == "applied_subset" else None),
                               proposed_count=original_count,
                               denied_ops=denied,
                               grant_result=session.grant_result,
                               attempt_id=attempt_id, backend="sheets", reason=reason, stage=stage)

    def unsent(status, message, reason=None):
        state = {"declined": "DECLINED", "no_change": "NOOP", "rejected": "ABORTED_PRE_SEND"}[status]
        label = "適用前に停止" if status == "rejected" and message != "禁止" else message
        if store.close_attempt(digest, attempt_id, label, state):
            return result(status, message, reason)
        return result("rejected" if status == "no_change" else status,
                      message + "（履歴を確認してください）", reason or "history_db", "reconcile")

    def applied():
        if not session.recorded:
            try:
                store.mark_unrecorded(digest, attempt_id, applied=True)
            except sqlite3.Error as exc:
                access.record_error(exc)
            if session.pending:
                session.grant_result = "failed"
            return result("applied_unrecorded", "変更は適用済みです．履歴の確定を確認してください．",
                          session.reason or "history_db", "reconcile")
        subset = session.approved_count < original_count
        return result("applied_subset" if subset else "applied", "自動適用" if session.automatic else "確認して適用")

    def unknown(reason):
        store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN")
        return result("unknown", "結果未確認", reason, "dispatch")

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
        if session.decline_veto:
            return unsent("declined", "却下", "vetoed")
        return unsent("declined", "見送り")

    try:
        if any(
                "artifact" in guard and guard["artifact"]["project"] != project for guard in plan.checks):
            raise ReviewError("照合元の案件が一致しません．", reason="request_invalid")
        session.policy_snapshot = store.snapshot_policy(plan.spreadsheet_id)
        decision = store.decide(plan)
        if decision == "禁止":
            return unsent("rejected", "禁止", "forbidden")
        session.legacy_append_review = store.legacy_append_review(plan)
        require_review = require_review or session.legacy_append_review
        session.stage = "prepare"
        http = connect()
        if not store.transition_attempt(attempt_id, "PREPARED", "REVIEW"):
            raise ReviewError("試行状態を確認できません．", reason="history_db")
        if decision != "許可" or require_review:
            groups = approval_groups(plan, _analysis_cache=session.formula_analyses)
            if len(groups) > 1 or any(destructive(item, plan.tabs) for item in plan.changes):
                return show_manual_review(http)
        reviewed = sheet_review.target(http, plan)
        if reviewed.title:
            try:
                store.set_book_title(plan.spreadsheet_id, reviewed.title)
            except sqlite3.Error:
                pass
        if not reviewed.batch.requests:
            return unsent("no_change", "変更なし")
        if decision == "許可" and not require_review:
            batch = reviewed.batch
            if not (batch.rich or batch.formulas or batch.overwrites):
                session.automatic = True
                gid = sheet_review.apply_once(http, plan, reviewed, before_send=session.before_send,
                                              on_approval=session.on_approval, approval_origin="policy")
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
