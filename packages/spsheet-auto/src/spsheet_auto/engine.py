"""Trusted side of the file queue. No policy or credentials come from proposals."""
from dataclasses import asdict
import hashlib
import json
import sqlite3
import time

from spsheet_write import cli
from spsheet_write.changes import ChangePlan, OPERATIONS, ReviewError, destructive

ACTIONS = {
    "create": "新しいタブの作成と初期設定",
    "managed": "この仕組みで作成したタブの更新",
    "append": "既存タブの末尾への追記",
    "edit": "既存タブの入力・上書きと書式設定",
    "delete": "タブ・行・列・値・名前付き範囲の削除",
}
STATES = ("確認", "許可", "禁止")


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


class Store:
    def __init__(self, path):
        # The review window waits for its one sender thread before resuming the queue.
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS rules (
                book TEXT, action TEXT, mode TEXT, expires INTEGER, PRIMARY KEY(book, action));
            CREATE TABLE IF NOT EXISTS managed (
                book TEXT, gid INTEGER, name TEXT, PRIMARY KEY(book, gid));
            CREATE TABLE IF NOT EXISTS jobs (
                digest TEXT PRIMARY KEY, book TEXT, created INTEGER, status TEXT, operations TEXT);
            CREATE TABLE IF NOT EXISTS reservations (digest TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS received (filename TEXT PRIMARY KEY);
        """)

    def rules(self, book):
        return {action: (mode, expiry) for action, mode, expiry in self.db.execute(
            "SELECT action,mode,expires FROM rules WHERE book=?", (book,))}

    def update(self, book, changes):
        with self.db:
            for action, (mode, expiry) in changes.items():
                if action not in ACTIONS or mode not in STATES:
                    raise ValueError("設定を確認してください．")
                self.db.execute("INSERT OR REPLACE INTO rules VALUES(?,?,?,?)",
                                (book, action, mode, expiry if mode == "許可" else 0))

    def required(self, plan):
        managed = set(self.db.execute("SELECT gid,name FROM managed WHERE book=?", (plan.spreadsheet_id,)))
        return classify(plan, managed)

    def decide(self, plan):
        actions, manual = self.required(plan)
        rules = self.rules(plan.spreadsheet_id)
        for action in actions:
            mode, expires = rules.get(action, ("確認", 0))
            if mode == "禁止":
                return "禁止"
            if mode != "許可" or (expires and expires <= time.time()):
                manual = True
        return "確認" if manual or not actions else "許可"

    def received(self):
        return {name for name, in self.db.execute("SELECT filename FROM received")}

    def reserve(self, digest):
        # Check pre-upgrade jobs as well as the exact selections sent to Sheets.
        return self.db.execute("""
            INSERT OR IGNORE INTO reservations SELECT ?
            WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE digest=?)
        """, (digest, digest)).rowcount == 1

    def claim(self, plan, filename=None):
        digest = fingerprint(plan)
        legacy = fingerprint(plan, legacy=True) if isinstance(plan, ChangePlan) else digest
        with self.db:
            if filename:
                self.db.execute("INSERT OR IGNORE INTO received VALUES(?)", (filename,))
            if legacy != digest and self.db.execute(
                    "SELECT 1 FROM jobs WHERE digest=?", (legacy,)).fetchone():
                self.reserve(digest)
                return None
            if not self.reserve(digest):
                return None
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            (digest, plan.spreadsheet_id, int(time.time()), "確認中", operations(plan)))
        return digest

    def record(self, digest, status):
        with self.db:
            self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, digest))

    def start_send(self, digest, plan):
        selected = fingerprint(plan)
        with self.db:
            if selected != digest and not self.reserve(selected):
                raise ReviewError("選択した変更は受付済みです．履歴とシートを確認してください．")
            self.db.execute("UPDATE jobs SET status=?, operations=? WHERE digest=?",
                            ("送信中・結果未確認", operations(plan), digest))

    def sent(self, digest, plan, reviewed, gid, status):
        book = plan.spreadsheet_id
        requests = reviewed[3].requests if isinstance(plan, ChangePlan) else plan.batch(gid)["requests"]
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

    def history(self):
        return self.db.execute("SELECT created,book,status,operations FROM jobs ORDER BY rowid DESC LIMIT 200").fetchall()


def operations(plan):
    if isinstance(plan, ChangePlan):
        return ", ".join(dict.fromkeys(OPERATIONS[item["op"]][0] for item in plan.changes))
    return "ピボットテーブルを作成"


class Session:
    """One claimed proposal. Persist permissions only after a confirmed write."""
    def __init__(self, store, digest):
        self.store = store
        self.digest = digest
        self.pending = {}
        self.submitted = None
        self.automatic = False

    def options(self, frame, plan, reviewed):
        from .gui import permission_options
        self.collect = permission_options(frame, plan, reviewed, self.store)

    def freeze(self):
        self.pending = self.collect()

    def applied(self, gid):
        chosen, reviewed = self.submitted
        self.store.sent(self.digest, chosen, reviewed, gid, "確認して適用")
        if self.pending:
            self.store.update(chosen.spreadsheet_id, self.pending)

    def before_send(self, plan, reviewed):
        verdict = self.store.decide(plan)
        if verdict == "禁止" or (self.automatic and verdict != "許可"):
            raise ReviewError("許可が変更されたか期限が切れました．適用を中止しました．")
        self.store.start_send(self.digest, plan)
        self.submitted = plan, reviewed


def process(store, plan, connect, *, require_review=False, filename=None, project=None):
    digest = store.claim(plan, filename)
    if not digest:
        return "受付済み"
    session = Session(store, digest)
    try:
        decision = store.decide(plan)
        if decision == "禁止":
            store.record(digest, "禁止")
            return "禁止"
        http = connect()
        if decision == "許可" and not require_review:
            reviewed = cli.target(http, plan)
            batch = reviewed[3] if isinstance(plan, ChangePlan) else None
            if batch and not batch.requests:
                store.record(digest, "変更なし")
                return "変更なし"
            if not batch or not (batch.rich or batch.formulas):
                session.automatic = True
                gid = cli.apply_once(http, plan, reviewed, before_send=session.before_send)
                store.sent(digest, plan, reviewed, gid, "自動適用")
                return "自動適用"
        options = {"project": project} if project else {}
        if cli.review(plan, http, session=session, **options) == 0 and session.submitted:
            return "確認して適用"
        result = "結果未確認" if session.submitted else "見送り"
    except ReviewError as exc:
        result = "結果未確認" if session.submitted else "適用前に停止"
        store.record(digest, result)
        return result if session.submitted else f"{result}　{exc}"
    except Exception:
        result = "結果未確認" if session.submitted else "適用前に停止"
    store.record(digest, result)
    return result
