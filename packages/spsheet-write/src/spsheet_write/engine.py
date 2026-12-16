"""Write authorization and idempotent application for on-demand execution."""
from dataclasses import asdict
import hashlib
import json
import math
import secrets
import sqlite3
import time
from decimal import Decimal, InvalidOperation

from spsheet_core import access
from spsheet_core import outcome
from spsheet_write import cli
from spsheet_write.changes import ChangePlan, OPERATIONS, ReviewError, Reviewed, SendRejected, destructive

ACTIONS = access.ACTIONS


def fingerprint(plan, *, legacy=False):
    data = asdict(plan)
    data.pop("purpose")
    if isinstance(plan, ChangePlan):
        for item in data["changes"]:
            item.pop("group", None)
        if not legacy:
            used = {item["sheet"] for item in data["changes"]}
            used.update(item["source"] for item in data["changes"] if item["op"] == "pivot")
            data["tabs"] = {name: gid for name, gid in plan.tabs.items() if name in used}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def classify(plan, managed):
    if not isinstance(plan, ChangePlan):
        return {"create"}, False
    required = set()
    manual = False
    for item in plan.changes:
        op, name = item["op"], item["sheet"]
        if destructive(item):
            required.add("delete")
        if name not in plan.tabs:
            required.add("create")
        elif op == "append":
            required.add("append")
        elif op not in ("remove", "delete", "unname"):
            required.add("managed" if (plan.tabs[name], name) in managed else "edit")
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
            if action == "append" and isinstance(plan, ChangePlan):
                gids = {plan.tabs[item["sheet"]] for item in plan.changes if item["op"] == "append" and item["sheet"] in plan.tabs}
                if not gids or any(not self.allows_append(book, gid) for gid in gids):
                    manual = True
        return "確認" if manual or not actions else "許可"

    def append_history(self, book, key, legacy_key):
        """Match v4 reservations and subsequent dispatches under the same write lock."""
        prior = set()
        for stored_key, owner, recorded_book, actual_book, state, effect in self.db.execute(
            "SELECT r.semantic_key,r.owner_attempt,r.book,a.book,a.state,a.effect FROM append_reservations r "
            "LEFT JOIN attempts a ON a.attempt_id=r.owner_attempt WHERE r.semantic_key IN (?,?)",
            (key, legacy_key),
        ):
            if not recorded_book or recorded_book != actual_book:
                return "unknown", None
            if recorded_book != book:
                if stored_key == legacy_key:  # v1 did not include the book.
                    continue
                return "unknown", None
            prior.add((state, effect, owner))
        if len(prior) > 1:
            return "unknown", None
        success = rejection = None
        last = None
        attempts = self.db.execute(
            "SELECT t.state,t.effect,a.attempt_id FROM append_attempts a "
            "LEFT JOIN attempts t ON t.attempt_id=a.attempt_id AND t.book=a.book "
            "WHERE a.book=? AND a.semantic_key=? ORDER BY a.rowid", (book, key),
        )
        for rows in (prior, attempts):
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

    def _bind_legacy(self, legacy, digest):
        # Preserve the old digest as evidence while pinning the matching canonical digest.
        # The alias is only made when a caller presents the corresponding old form.
        row = self.db.execute("SELECT book FROM jobs WHERE digest=?", (legacy,)).fetchone()
        if row:
            canonical_exists = self.db.execute(
                "SELECT 1 FROM reservations WHERE digest=?", (digest,)
            ).fetchone()
            self.db.execute(
                "INSERT OR IGNORE INTO legacy_job_aliases "
                "(legacy_digest,canonical_digest,book,created,reservation_owned) VALUES(?,?,?,?,?)",
                (legacy, digest, row[0], int(time.time()), 0 if canonical_exists else 1),
            )
            if not canonical_exists:
                self.db.execute("INSERT OR IGNORE INTO reservations VALUES(?)", (digest,))
            return True
        return bool(self.db.execute(
            "SELECT 1 FROM legacy_job_aliases WHERE canonical_digest=?", (digest,)
        ).fetchone())

    def claim(self, plan, book=None):
        digest = fingerprint(plan)
        legacy = fingerprint(plan, legacy=True) if isinstance(plan, ChangePlan) else digest
        with self.db:
            if self._bind_legacy(legacy, digest):
                return None
            attempt_id = self.create_attempt(book or plan.spreadsheet_id,
                                             attempt_action(plan),
                                             request_ref=outcome.request_ref.get() or "R-" + secrets.token_hex(16),
                                             proposal_ref=fingerprint(plan),
                                             selected_count=0, unselected_count=operation_count(plan),
                                             in_transaction=True)
            if not self.reserve_owned(digest, attempt_id,
                                      fingerprint(getattr(plan, "_source_proposal", plan)),
                                      selected_op_ids(plan), book=book or plan.spreadsheet_id):
                self.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt_id,))
                return None
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            (digest, book or plan.spreadsheet_id, int(time.time()), "確認中", operations(plan)))
        return digest

    def claim_retry(self, plan, book=None):
        """Create a human-confirmed attempt only after a known pre-send outcome."""
        digest = fingerprint(plan)
        legacy = fingerprint(plan, legacy=True) if isinstance(plan, ChangePlan) else digest
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._bind_legacy(legacy, digest)
            owner = self.db.execute(
                "SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)
            ).fetchone()
            opaque = self.db.execute("SELECT 1 FROM reservations WHERE digest=?", (digest,)).fetchone()
            if opaque and owner is None:
                alias = self.db.execute(
                    "SELECT 1 FROM legacy_job_aliases WHERE canonical_digest=? AND reservation_owned=1",
                    (digest,),
                ).fetchone()
                if not alias:
                    return None
            if owner:
                previous = self.db.execute(
                    "SELECT proposal_ref,state,effect FROM attempts WHERE attempt_id=?", (owner[0],)
                ).fetchone()
                safe_owner_states = {"PREPARED", "REVIEW", "READY", "REJECTED_NOT_APPLIED",
                                     "ABORTED_PRE_SEND", "DECLINED", "NOOP"}
                if (previous is None or previous[0] not in (digest, legacy)
                        or previous[1] not in safe_owner_states or previous[2] not in ("", "none")):
                    return None
            attempts = self.db.execute(
                "SELECT state,effect FROM attempts WHERE proposal_ref IN (?,?) ORDER BY created,attempt_id",
                (digest, legacy),
            ).fetchall()
            if owner and not self.db.execute(
                    "SELECT 1 FROM attempts WHERE attempt_id=? AND proposal_ref IN (?,?)",
                    (owner[0], digest, legacy)).fetchone():
                return None
            if attempts:
                safe = {"PREPARED", "REVIEW", "READY", "REJECTED_NOT_APPLIED",
                        "ABORTED_PRE_SEND", "DECLINED", "NOOP"}
                if any(state not in safe or effect not in ("", "none") for state, effect in attempts):
                    return None
            else:
                statuses = self.db.execute(
                    """SELECT status FROM jobs
                       WHERE digest IN (?,?) OR digest IN
                         (SELECT digest FROM retry_attempts WHERE proposal_digest=?)
                       ORDER BY rowid""", (digest, legacy, digest)
                ).fetchall()
                retryable = {"見送り", "禁止", "適用前に停止", "送信拒否",
                             "候補出力前に拒否", "候補出力前に停止"}
                if not statuses or any(status not in retryable for (status,) in statuses):
                    return None
            unsafe_history = {"自動適用", "確認して適用", "適用済み・履歴未確定",
                              "結果未確認", "送信中・結果未確認", "候補出力済み",
                              "索引未確定", "公開済み"}
            old_statuses = self.db.execute(
                "SELECT status FROM jobs WHERE digest IN (?,?)", (digest, legacy)
            ).fetchall()
            if any(status in unsafe_history for (status,) in old_statuses):
                return None
            attempt = "retry-" + secrets.token_hex(24)
            attempt_id = self.create_attempt(book or plan.spreadsheet_id,
                                             attempt_action(plan),
                                             request_ref=outcome.request_ref.get() or "R-" + secrets.token_hex(16),
                                             proposal_ref=fingerprint(plan),
                                             selected_count=0, unselected_count=operation_count(plan),
                                             in_transaction=True)
            if owner:
                self.db.execute(
                    "UPDATE reservation_owners SET owner_attempt=?,proposal_ref=?,selected_op_ids=? WHERE digest=?",
                    (attempt_id, digest, json.dumps(selected_op_ids(plan), separators=(",", ":")), digest),
                )
            elif opaque:
                self.db.execute(
                    "INSERT INTO reservation_owners VALUES(?,?,?,?)",
                    (digest, attempt_id, digest,
                     json.dumps(selected_op_ids(plan), ensure_ascii=False, separators=(",", ":"))),
                )
            if not self.reserve_owned(attempt, attempt_id,
                                      fingerprint(getattr(plan, "_source_proposal", plan)),
                                      selected_op_ids(plan), book=book or plan.spreadsheet_id):
                self.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt_id,))
                return None
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            (attempt, book or plan.spreadsheet_id, int(time.time()),
                             "再確認中", operations(plan)))
            self.db.execute("INSERT INTO retry_attempts VALUES(?,?,?)",
                            (attempt, digest, int(time.time())))
        return attempt

    def stopped_before_send(self, plan):
        """Whether the attempt holding this proposal's reservation ended without sending anything."""
        row = self.db.execute(
            "SELECT a.state,a.effect FROM reservation_owners o JOIN attempts a ON a.attempt_id=o.owner_attempt "
            "WHERE o.digest=?", (fingerprint(plan),)).fetchone()
        return bool(row) and row[0] in {"REJECTED_NOT_APPLIED", "ABORTED_PRE_SEND", "DECLINED", "NOOP"} \
            and row[1] in ("", "none")

    def claim_new_append(self, plan, prior_attempt_id, book=None):
        """Consume one applied append attempt to authorize a deliberate identical re-entry."""
        if not isinstance(plan, ChangePlan) or not plan.changes or any(
                item["op"] != "append" for item in plan.changes):
            return None
        book = book or plan.spreadsheet_id
        if book != plan.spreadsheet_id:
            return None
        semantic_key = append_semantic_key(plan)
        if semantic_key is None:
            return None
        digest = "newappend-" + secrets.token_hex(24)
        proposal_ref = fingerprint(plan)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            history, latest = self.append_history(book, semantic_key, append_semantic_key(plan, legacy=True))
            if history != "applied" or latest != prior_attempt_id:
                return None
            attempt_id = self.create_attempt(
                book, attempt_action(plan), request_ref=outcome.request_ref.get() or "R-" + secrets.token_hex(16),
                proposal_ref=proposal_ref, selected_count=0,
                unselected_count=operation_count(plan), in_transaction=True,
            )
            try:
                self.db.execute(
                    "INSERT INTO new_append_authorizations VALUES(?,?,?,?,?)",
                    (prior_attempt_id, attempt_id, book, semantic_key, int(time.time())),
                )
            except sqlite3.IntegrityError:
                self.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt_id,))
                return None
            if not self.reserve_owned(digest, attempt_id, proposal_ref, selected_op_ids(plan), book=book):
                self.db.execute("DELETE FROM new_append_authorizations WHERE consumed_attempt_id=?",
                                (attempt_id,))
                self.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt_id,))
                return None
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            (digest, book, int(time.time()), "再入力の確認中", operations(plan)))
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

    def transition(self, attempt_id, expected, state, effect=None):
        return self.transition_attempt(attempt_id, expected, state, effect=effect)

    def abort_pre_send(self, attempt_id):
        return (self.transition(attempt_id, "REVIEW", "ABORTED_PRE_SEND", "none")
                or self.transition(attempt_id, "PREPARED", "ABORTED_PRE_SEND", "none"))

    def start_send(self, digest, plan, *, attempt_id, automatic=False, retry_of=None,
                   total_count=None, policy_snapshot=None, new_append_after=None):
        selected = fingerprint(plan)
        with self.db:
            # A manager can change grants during a review or a network read.
            # Check the final selection and reserve it under the same short lock.
            self.db.execute("BEGIN IMMEDIATE")
            original = getattr(plan, "_source_proposal", plan)
            if original is not plan and self.decide(original) == "禁止":
                raise ReviewError("元の提案に禁止された操作があります．適用を中止しました．")
            if automatic and policy_snapshot is not None and (
                policy_snapshot.book != plan.spreadsheet_id
                or self.policy_revision(plan.spreadsheet_id) != policy_snapshot.book_rev
                or self.global_revision() != policy_snapshot.global_rev
            ):
                raise ReviewError("確認中に許可設定が更新されました．自動適用を中止しました．")
            verdict = self.decide(plan)
            if verdict == "禁止" or (automatic and verdict != "許可"):
                raise ReviewError("許可が変更されたか期限が切れました．適用を中止しました．")
            proposal_ref = fingerprint(original)
            op_ids = selected_op_ids(plan)
            try:
                append_key = append_semantic_key(plan)
                legacy_append_key = append_semantic_key(plan, legacy=True)
            except (ValueError, OverflowError):
                raise ReviewError("追記値の重複照合に失敗したため適用を中止しました．") from None
            if append_key is not None:
                history, owner = self.append_history(plan.spreadsheet_id, append_key, legacy_append_key)
                if new_append_after is not None:
                    authorization = self.db.execute(
                        "SELECT 1 FROM new_append_authorizations WHERE prior_attempt_id=? "
                        "AND consumed_attempt_id=? AND book=? AND semantic_key=?",
                        (new_append_after, attempt_id, plan.spreadsheet_id, append_key),
                    ).fetchone()
                    if not authorization or history != "applied" or owner != new_append_after:
                        raise ReviewError("追記の再入力承認と対象が一致しません．")
                elif history != "none" and not (retry_of and history == "rejected"):
                    raise ReviewError("同一の追記または未確定の予約があります．履歴を照合してください．")
            elif new_append_after is not None:
                raise ReviewError("承認対象に追記がありません．")
            reservation_digest = (digest if new_append_after is not None
                                  or (retry_of and selected == retry_of) else selected)
            if not self.reserve_owned(reservation_digest, attempt_id, proposal_ref, op_ids,
                                      append_key=append_key, book=plan.spreadsheet_id,
                                      legacy_append_key=legacy_append_key):
                raise ReviewError("選択した変更は受付済みです．履歴とシートを確認してください．")
            if append_key is not None and not self.db.execute(
                    "INSERT INTO append_attempts VALUES(?,?,?,?)",
                    (attempt_id, plan.spreadsheet_id, append_key, int(time.time())),
            ).rowcount:
                raise ReviewError("追記試行を記録できません．")
            self.db.execute("UPDATE jobs SET status=?, operations=? WHERE digest=?",
                            ("送信中・結果未確認", operations(plan), digest))
            if not self.db.execute(
                    "UPDATE attempts SET state='DISPATCHING',selected_count=?,unselected_count=? "
                    "WHERE attempt_id=? AND state='REVIEW'",
                    (operation_count(plan), max((total_count or operation_count(plan))-operation_count(plan), 0),
                     attempt_id)).rowcount:
                raise ReviewError("試行状態が変わったため送信を中止しました．")

    def rejected(self, digest, plan, retry_of, attempt_id):
        """Close a send that Sheets refused. Nothing was applied, so the selection may be retried."""
        selected = fingerprint(plan)
        with self.db:
            closed = self.db.execute(
                "UPDATE jobs SET status='送信拒否' WHERE digest=? AND status='送信中・結果未確認'",
                (digest,)).rowcount
            # start_send reserved this selection itself; it raises instead when one already exists.
            if closed and selected not in (digest, retry_of):
                self.release_owned_reservation(selected, attempt_id)
            if closed:
                if not self.db.execute(
                        "UPDATE attempts SET state='REJECTED_NOT_APPLIED',effect='none' "
                        "WHERE attempt_id=? AND state='DISPATCHING'", (attempt_id,)).rowcount:
                    raise sqlite3.DatabaseError("拒否された試行状態を確認できません．")
                self.release_append_reservation(attempt_id)

    def sent(self, digest, plan, reviewed, gid, status, attempt_id):
        book = plan.spreadsheet_id
        if reviewed.ticket is not None:
            requests = json.loads(reviewed.ticket.payload)["requests"]
        else:
            requests = reviewed.batch.requests if reviewed.batch is not None else plan.batch(gid)["requests"]
        with self.db:
            for req in requests:
                if "addSheet" in req:
                    props = req["addSheet"]["properties"]
                    self.db.execute("INSERT OR REPLACE INTO managed VALUES(?,?,?)",
                                    (book, props["sheetId"], props["title"]))
                if "deleteSheet" in req or "updateSheetProperties" in req:
                    props = req.get("deleteSheet") or req["updateSheetProperties"]["properties"]
                    self.db.execute("DELETE FROM managed WHERE book=? AND gid=?", (book, props["sheetId"]))
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))
            if not self.db.execute(
                    "UPDATE attempts SET state='APPLIED',effect='applied' WHERE attempt_id=? AND state='DISPATCHING'",
                    (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("試行履歴を確定できません．")
            self.release_append_reservation(attempt_id)

    def mark_applied_unrecorded(self, digest, attempt_id):
        """Persist an observed ACK as pending history without changing its known effect."""
        with self.db:
            row = self.db.execute("SELECT state,effect FROM attempts WHERE attempt_id=?",
                                  (attempt_id,)).fetchone()
            if not row:
                raise sqlite3.DatabaseError("試行記録がありません．")
            if row[0] == "APPLIED" and row[1] == "applied":
                return True
            if not self.db.execute(
                    "UPDATE attempts SET state='HISTORY_PENDING',effect='applied' "
                    "WHERE attempt_id=? AND state IN ('DISPATCHING','HISTORY_PENDING')",
                    (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("適用済みの試行状態を確認できません．")
            if not self.db.execute(
                    "UPDATE jobs SET status='適用済み・履歴未確定' WHERE digest=?", (digest,)).rowcount:
                raise sqlite3.DatabaseError("適用済みの受付記録を確認できません．")
            return True

    def mark_rejected_unrecorded(self, digest, attempt_id):
        """Persist a confirmed non-application when the normal rejection transaction failed."""
        with self.db:
            if not self.db.execute(
                    "UPDATE attempts SET state='HISTORY_PENDING',effect='none' "
                    "WHERE attempt_id=? AND state IN ('DISPATCHING','HISTORY_PENDING')",
                    (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("拒否された試行状態を確認できません．")
            if not self.db.execute(
                    "UPDATE jobs SET status='送信拒否・履歴未確定' WHERE digest=?", (digest,)).rowcount:
                raise sqlite3.DatabaseError("拒否された受付記録を確認できません．")
            return True


def operations(plan):
    if isinstance(plan, ChangePlan):
        return ", ".join(dict.fromkeys(OPERATIONS[item["op"]][0] for item in plan.changes))
    return "GASソースの変更" if hasattr(plan, "edits") else "ピボットテーブルを作成"


def operation_count(plan):
    return len(plan.changes) if isinstance(plan, ChangePlan) else len(plan.edits) if hasattr(plan, "edits") else 1


def attempt_action(plan):
    return "sheets_write" if isinstance(plan, ChangePlan) else "gas" if hasattr(plan, "edits") else "pivot_create"


def selected_op_ids(plan):
    if isinstance(plan, ChangePlan):
        ids = getattr(plan, "_op_ids", tuple(range(len(plan.changes))))
        return tuple(str(value) for value in ids)
    return ("0",)


def append_semantic_key(plan, *, legacy=False):
    """Return a typed, ordered key for append effects, independent of unrelated proposal fields."""
    if not isinstance(plan, ChangePlan):
        return None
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
        return None
    if not legacy:
        rows.insert(0, ["book", plan.spreadsheet_id])
    body = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return ("append:v1:" if legacy else "append:v2:") + hashlib.sha256(body).hexdigest()


class Session:
    """One claimed proposal. Persist permissions only after a confirmed write."""
    def __init__(self, store, digest, retry_of=None, attempt_id=None, proposal=None,
                 new_append_after=None):
        self.store = store
        self.digest = digest
        self.pending = {}
        self.submitted = None
        self.recorded = False
        self.error = None
        self.reason = None
        self.reviewed = None
        self.reviewed_plan = None
        self.review_shell = None
        self.automatic = False
        self.policy_snapshot = None
        self.retry_of = retry_of
        self.new_append_after = new_append_after
        self.rejected = None
        self.attempt_id = attempt_id
        self.proposal = proposal
        self.grant_result = "unchanged"
        self.remote_applied = False

    def options(self, frame, plan, reviewed):
        from .gui import permission_options
        self.policy_snapshot = self.store.snapshot_policy(plan.spreadsheet_id)
        self.collect = permission_options(frame, plan, reviewed, self.store)

    def freeze(self):
        self.pending = self.collect()
        self.collect = None

    def applied(self, gid):
        chosen, reviewed = self.submitted
        self.remote_applied = True
        self.store.sent(self.digest, chosen, reviewed, gid, "確認して適用", self.attempt_id)
        self.recorded = True
        if self.pending:
            try:
                payload = dict(self.pending)
                expected = payload.pop("__policy_snapshot__", self.policy_snapshot)
                dirty = payload.pop("__dirty_fields__", ())
                changes = payload.pop("__changes__", None)
                if changes is None:
                    changes, payload = dict(payload), {}
                    dirty = tuple(f"rules.{key}" for key in changes)
                if "__scopes__" in payload:
                    headers, append_tabs = payload.pop("__scopes__")
                    payload["headers"], payload["append_ids"] = headers, append_tabs
                if "__disclosure__" in payload:
                    payload["disclosure"] = payload.pop("__disclosure__")
                if "__auto_disclosure__" in payload:
                    payload["auto_disclosure"] = payload.pop("__auto_disclosure__")
                update = self.store.compare_update(chosen.spreadsheet_id, expected, dirty, changes, **payload)
                from spsheet_core.access import PolicyConflict, PolicyExpired, PolicyUpdated
                if isinstance(update, PolicyConflict):
                    self.grant_result = "conflict"
                elif isinstance(update, PolicyExpired):
                    self.grant_result = "conflict"
                elif isinstance(update, PolicyUpdated):
                    self.grant_result = "saved"
            except Exception as exc:
                access.record_error(exc)
                self.grant_result = "failed"

    def before_send(self, plan, reviewed):
        self.store.start_send(self.digest, plan, automatic=self.automatic,
                              retry_of=self.retry_of, attempt_id=self.attempt_id,
                              total_count=operation_count(self.proposal), policy_snapshot=self.policy_snapshot,
                              new_append_after=self.new_append_after)
        self.submitted = plan, reviewed


def process(store, plan, connect, *, require_review=False, project=None, retry=False,
            new_append_after=None):
    if retry and new_append_after is not None:
        return outcome.Outcome("invalid", "再確認と追記の再入力は同時に指定できません．")
    require_review = require_review or retry or new_append_after is not None
    if new_append_after is not None:
        digest = store.claim_new_append(plan, new_append_after)
    else:
        digest = store.claim_retry(plan) if retry else store.claim(plan)
    if not digest:
        message = ("指定した適用済み追記を確認できないか，すでに使用済みです"
                   if new_append_after is not None else
                   "前回の状態を確認できないため，再確認できません" if retry else "受付済み")
        reason = ("retry_available" if not retry and new_append_after is None and store.stopped_before_send(plan)
                  else "already_submitted")
        # Nothing was selected or sent by this request.
        return outcome.Outcome("duplicate", message, unselected_count=operation_count(plan),
                               backend="sheets", reason=reason)
    attempt_id = store.attempt_for(digest)
    session = Session(store, digest, retry_of=fingerprint(plan) if retry else None,
                      attempt_id=attempt_id, proposal=plan, new_append_after=new_append_after)
    selected_count = operation_count(plan)
    unselected_count = 0

    def result(status, message, chosen=None, reason=None):
        chosen = chosen or (session.submitted[0] if session.submitted else None)
        selected = operation_count(chosen) if chosen is not None else 0
        unselected = max(selected_count - selected, 0)
        if reason is not None:
            store.set_attempt_reason(attempt_id, reason)
        return outcome.Outcome(status, message, selected_count=selected,
                               unselected_count=unselected,
                               grant_result=session.grant_result,
                               attempt_id=attempt_id, backend="sheets", reason=reason)

    def _show_manual_review(http, reviewed=None):
        session.reviewed_plan = plan
        if reviewed is not None:
            # Reuse the exact observation that made an automatically eligible proposal
            # fall back to a human review. This avoids a redundant GET and keeps the
            # review ticket bound to the same observed state.
            session.reviewed = reviewed
        try:
            cli.review(plan, http, session=session, project=project)
        except Exception as exc:
            if not session.remote_applied:
                raise
            access.record_error(exc)
        if session.recorded or session.remote_applied:
            chosen = session.submitted[0] if session.submitted else plan
            if session.remote_applied and not session.recorded:
                try:
                    store.mark_applied_unrecorded(digest, attempt_id)
                except sqlite3.Error:
                    pass
                return result("applied_unrecorded", "変更は適用済みです．履歴の確定を確認してください．",
                              chosen)
            status = "applied_subset" if operation_count(chosen) < selected_count else "applied"
            return result(status, "確認して適用", chosen)
        if session.rejected is not None:
            raise session.rejected
        if session.submitted:
            # The GUI can return after the human closes its result view. Once the
            # request crossed the dispatch boundary, that is never a decline.
            store.transition(attempt_id, "DISPATCHING", "UNKNOWN", "unknown")
            store.record(digest, "結果未確認")
            return result("unknown", "結果未確認", session.submitted[0])
        if session.error:
            store.record(digest, "適用前に停止")
            store.abort_pre_send(attempt_id)
            return result("rejected", f"適用前に停止　{session.error}", reason=session.reason or "precheck")
        store.record(digest, "見送り")
        store.transition(attempt_id, "REVIEW", "DECLINED", "none")
        return result("declined", "見送り")

    def show_manual_review(http, reviewed=None):
        try:
            return _show_manual_review(http, reviewed)
        finally:
            # The collector closes over a Tk StringVar. Release it on the UI thread
            # even if the user declined before freeze or a worker retained the session.
            session.collect = None
            shell = session.review_shell
            if shell is not None:
                session.review_shell = None
                shell.destroy()

    try:
        session.policy_snapshot = store.snapshot_policy(plan.spreadsheet_id)
        decision = store.decide(plan)
        if decision == "禁止":
            with store.db:
                if not store.db.execute(
                        "UPDATE attempts SET state='DECLINED',effect='none' "
                        "WHERE attempt_id=? AND state='PREPARED'", (attempt_id,)).rowcount:
                    raise sqlite3.DatabaseError("禁止された試行状態を確認できません．")
                if not store.db.execute(
                        "UPDATE jobs SET status='禁止' WHERE digest=?", (digest,)).rowcount:
                    raise sqlite3.DatabaseError("禁止された受付記録を確認できません．")
            return result("rejected", "禁止", reason="forbidden")
        http = connect()
        if (isinstance(plan, ChangePlan) and (decision != "許可" or require_review)
                and (len(cli.approval_groups(plan)) > 1 or any(destructive(item) for item in plan.changes))):
            store.transition(attempt_id, "PREPARED", "REVIEW")
            return show_manual_review(http)
        reviewed = Reviewed.from_value(cli.target(http, plan))
        store.transition(attempt_id, "PREPARED", "REVIEW")
        if reviewed.title:
            try:
                store.set_book_title(plan.spreadsheet_id, reviewed.title)
            except sqlite3.Error:
                pass
        if reviewed.batch is not None and not reviewed.batch.requests:
            store.record(digest, "変更なし")
            store.transition(attempt_id, "REVIEW", "NOOP", "none")
            return result("no_change", "変更なし")
        if decision == "許可" and not require_review:
            batch = reviewed.batch
            if not batch or not (batch.rich or batch.formulas or batch.overwrites):
                session.automatic = True
                gid = cli.apply_once(http, plan, reviewed, before_send=session.before_send,
                                     approval_origin="policy")
                session.remote_applied = True
                try:
                    store.sent(digest, plan, reviewed, gid, "自動適用", attempt_id)
                    session.recorded = True
                except sqlite3.Error:
                    try:
                        store.mark_applied_unrecorded(digest, attempt_id)
                    except sqlite3.Error:
                        pass
                    return result("applied_unrecorded", "変更は適用済みです．履歴の確定を確認してください．", plan)
                return result("applied", "自動適用")
        return show_manual_review(http, reviewed)
    except SendRejected as exc:
        chosen = session.submitted[0] if session.submitted else plan
        reason = outcome.http_reason(exc.status)
        try:
            store.rejected(digest, chosen, session.retry_of, attempt_id)
        except sqlite3.Error:
            try:
                store.mark_rejected_unrecorded(digest, attempt_id)
            except sqlite3.Error:
                pass
            return result("rejected", f"送信拒否　{exc}（履歴の確定を確認してください）", chosen, reason)
        return result("rejected", f"送信拒否　{exc}", chosen, reason)
    except ReviewError as exc:
        if session.submitted:
            state = "UNKNOWN"
            status = "unknown"
            message = f"結果未確認　{exc}"
            try:
                store.transition(attempt_id, "DISPATCHING", state, "unknown")
            except sqlite3.Error:
                pass
        else:
            status = "rejected"
            message = f"適用前に停止　{exc}"
            try:
                store.abort_pre_send(attempt_id)
            except sqlite3.Error:
                pass
        try:
            store.record(digest, "結果未確認" if session.submitted else "適用前に停止")
        except sqlite3.Error:
            if not session.submitted:
                raise
        return result(status, message, session.submitted[0] if session.submitted else None,
                      None if session.submitted else "precheck")
    except Exception as exc:
        access.record_error(exc)
        status = "unknown" if session.submitted else "rejected"
        state = "DISPATCHING" if session.submitted else "REVIEW"
        if session.submitted:
            try:
                store.transition(attempt_id, state, "UNKNOWN", "unknown")
            except sqlite3.Error:
                pass
        else:
            try:
                store.abort_pre_send(attempt_id)
            except sqlite3.Error:
                pass
        try:
            store.record(digest, "結果未確認" if session.submitted else "適用前に停止")
        except sqlite3.Error:
            pass
        return result(status, "結果未確認" if session.submitted else "適用前に停止",
                      session.submitted[0] if session.submitted else None,
                      None if session.submitted else outcome.reason_for(exc))
