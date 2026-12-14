"""Write authorization and idempotent application for on-demand execution."""
from dataclasses import asdict
import hashlib
import json
import secrets
import sqlite3
import time

from spsheet_core import access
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
            # Partial review drops unrelated tab IDs. Ignore them on resubmission too.
            used = {item["sheet"] for item in plan.changes}
            used.update(item["source"] for item in plan.changes if item["op"] == "pivot")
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

    def reserve(self, digest):
        # Check pre-upgrade jobs as well as the exact selections sent to Sheets.
        return self.db.execute("""
            INSERT OR IGNORE INTO reservations SELECT ?
            WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE digest=?)
        """, (digest, digest)).rowcount == 1

    def _bind_legacy(self, legacy, digest):
        # A legacy proposal can differ only in tabs omitted by a partial review.
        # Do not repurpose a reservation made by another proposal's selection.
        if legacy != digest and self.db.execute(
                "SELECT 1 FROM jobs WHERE digest=?", (legacy,)).fetchone():
            if self.reserve(digest):
                self.db.execute("INSERT INTO retry_attempts VALUES(?,?,?)",
                                (legacy, digest, int(time.time())))
            return True
        return False

    def claim(self, plan, book=None):
        digest = fingerprint(plan)
        legacy = fingerprint(plan, legacy=True) if isinstance(plan, ChangePlan) else digest
        with self.db:
            if self._bind_legacy(legacy, digest):
                return None
            if not self.reserve(digest):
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
            if not self.db.execute("""SELECT 1 FROM jobs WHERE digest=?
                    OR digest IN (SELECT digest FROM retry_attempts WHERE proposal_digest=?)""",
                    (digest, digest)).fetchone():
                return None
            statuses = self.db.execute(
                """SELECT status FROM jobs
                   WHERE digest IN (?,?)
                      OR digest IN (SELECT digest FROM retry_attempts WHERE proposal_digest=?)
                   ORDER BY rowid""", (digest, legacy, digest)
            ).fetchall()
            # start_send commits "送信中・結果未確認" before any batch is sent. Callers hold the
            # per-user execution lock, so a pending review found here belongs to an interrupted run
            # and was never sent.
            retryable = {"見送り", "禁止", "適用前に停止", "送信拒否", "確認中", "再確認中"}
            if not statuses or any(status not in retryable for (status,) in statuses):
                return None
            attempt = "retry-" + secrets.token_hex(24)
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            (attempt, book or plan.spreadsheet_id, int(time.time()),
                             "再確認中", operations(plan)))
            self.db.execute("INSERT INTO retry_attempts VALUES(?,?,?)",
                            (attempt, digest, int(time.time())))
        return attempt

    def record(self, digest, status):
        with self.db:
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))

    def start_send(self, digest, plan, *, automatic=False, retry_of=None):
        selected = fingerprint(plan)
        with self.db:
            # A manager can change grants during a review or a network read.
            # Check the final selection and reserve it under the same short lock.
            self.db.execute("BEGIN IMMEDIATE")
            verdict = self.decide(plan)
            if verdict == "禁止" or (automatic and verdict != "許可"):
                raise ReviewError("許可が変更されたか期限が切れました．適用を中止しました．")
            reusable = retry_of if retry_of and selected == retry_of else digest
            if selected != reusable and not self.reserve(selected):
                raise ReviewError("選択した変更は受付済みです．履歴とシートを確認してください．")
            self.db.execute("UPDATE jobs SET status=?, operations=? WHERE digest=?",
                            ("送信中・結果未確認", operations(plan), digest))

    def rejected(self, digest, plan, retry_of=None):
        """Close a send that Sheets refused. Nothing was applied, so the selection may be retried."""
        selected = fingerprint(plan)
        with self.db:
            closed = self.db.execute(
                "UPDATE jobs SET status='送信拒否' WHERE digest=? AND status='送信中・結果未確認'",
                (digest,)).rowcount
            # start_send reserved this selection itself; it raises instead when one already exists.
            if closed and selected not in (digest, retry_of):
                self.db.execute("DELETE FROM reservations WHERE digest=?", (selected,))

    def sent(self, digest, plan, reviewed, gid, status):
        book = plan.spreadsheet_id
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


def operations(plan):
    if isinstance(plan, ChangePlan):
        return ", ".join(dict.fromkeys(OPERATIONS[item["op"]][0] for item in plan.changes))
    return "GASソースの変更" if hasattr(plan, "edits") else "ピボットテーブルを作成"


class Session:
    """One claimed proposal. Persist permissions only after a confirmed write."""
    def __init__(self, store, digest, retry_of=None):
        self.store = store
        self.digest = digest
        self.pending = {}
        self.submitted = None
        self.recorded = False
        self.error = None
        self.reviewed = None
        self.reviewed_plan = None
        self.automatic = False
        self.retry_of = retry_of
        self.rejected = None

    def options(self, frame, plan, reviewed):
        from .gui import permission_options
        self.collect = permission_options(frame, plan, reviewed, self.store)

    def freeze(self):
        self.pending = self.collect()

    def applied(self, gid):
        chosen, reviewed = self.submitted
        self.store.sent(self.digest, chosen, reviewed, gid, "確認して適用")
        self.recorded = True
        if self.pending:
            self.store.update(chosen.spreadsheet_id, self.pending)

    def before_send(self, plan, reviewed):
        self.store.start_send(self.digest, plan, automatic=self.automatic,
                              retry_of=self.retry_of)
        self.submitted = plan, reviewed


def process(store, plan, connect, *, require_review=False, project=None, retry=False):
    require_review = require_review or retry
    digest = store.claim_retry(plan) if retry else store.claim(plan)
    if not digest:
        return "前回の状態を確認できないため，再確認できません" if retry else "受付済み"
    session = Session(store, digest, retry_of=fingerprint(plan) if retry else None)
    try:
        decision = store.decide(plan)
        if decision == "禁止":
            store.record(digest, "禁止")
            return "禁止"
        http = connect()
        reviewed = Reviewed.from_value(cli.target(http, plan))
        if reviewed.title:
            try:
                store.set_book_title(plan.spreadsheet_id, reviewed.title)
            except sqlite3.Error:
                pass
        if reviewed.batch is not None and not reviewed.batch.requests:
            store.record(digest, "変更なし")
            return "変更なし"
        if decision == "許可" and not require_review:
            batch = reviewed.batch
            if not batch or not (batch.rich or batch.formulas or batch.overwrites):
                session.automatic = True
                gid = cli.apply_once(http, plan, reviewed, before_send=session.before_send)
                store.sent(digest, plan, reviewed, gid, "自動適用")
                return "自動適用"
        session.reviewed = reviewed
        session.reviewed_plan = plan
        if cli.review(plan, http, session=session, project=project) == 0 and session.submitted:
            return "確認して適用"
        if session.recorded:
            return "確認して適用"
        if session.rejected is not None:
            raise session.rejected
        if not session.submitted and session.error:
            store.record(digest, "適用前に停止")
            return f"適用前に停止　{session.error}"
        result = "結果未確認" if session.submitted else "見送り"
    except SendRejected as exc:
        chosen = session.submitted[0] if session.submitted else plan
        try:
            store.rejected(digest, chosen, session.retry_of)
        except sqlite3.Error:
            return "結果未確認"
        return f"送信拒否　{exc}"
    except ReviewError as exc:
        result = "結果未確認" if session.submitted else "適用前に停止"
        try:
            store.record(digest, result)
        except sqlite3.Error:
            if not session.submitted:
                raise
        return result if session.submitted else f"{result}　{exc}"
    except Exception as exc:
        access.record_error(exc)
        result = "結果未確認" if session.submitted else "適用前に停止"
    try:
        store.record(digest, result)
    except sqlite3.Error:
        if session.submitted:
            return "結果未確認"
        raise
    return result
