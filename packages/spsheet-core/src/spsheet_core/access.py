"""Shared on-demand execution, permission storage and history. No Google calls here."""
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time

from . import protection, outcome

ACTIONS = {
    "create": "新しいタブの作成と初期設定",
    "managed": "この仕組みで作成したタブの更新",
    "append": "既存タブの末尾への追記",
    "edit": "既存タブの入力・上書きと書式設定",
    "delete": "タブ・行・列・値・名前付き範囲の削除",
    "gas_edit": "GASソースの変更",
}
READS = {
    "structure": "構造と数式の取得",
    "header": "見出し行の値の取得",
    "cells": "任意のセルの値",
    "gas": "GASソースの共有",
}
STATES = ("確認", "許可", "禁止")
ALWAYS_REVIEWED = {"cells", "gas", "edit", "delete", "gas_edit"}
ATTEMPT_STATES = {
    "PREPARED", "REVIEW", "READY", "DISPATCHING", "APPLIED", "REJECTED_NOT_APPLIED",
    "UNKNOWN", "HISTORY_PENDING", "ABORTED_PRE_SEND", "NOOP", "DECLINED", "EXPORTED",
    "PRIVATE_STAGE", "VISIBLE_UNCONFIRMED", "PUBLISHED",
}
ATTEMPT_EFFECTS = {"", "none", "applied", "unknown", "exported", "published", "possibly_visible"}
ATTEMPT_RESOLUTIONS = {"", "unresolved", "verified_applied", "verified_not_applied", "manual_review"}
LEGACY_HISTORY = {
    "applied": ("取得", "自動適用", "確認して適用", "変更なし", "候補出力済み", "適用済み"),
    "failure": ("見送り", "禁止", "適用前に停止", "送信拒否", "候補出力前に拒否",
                "候補出力前に停止", "取得失敗", "取得中止"),
    "unresolved": ("結果未確認", "送信中・結果未確認", "適用済み・履歴未確定", "索引未確定"),
}


@dataclass(frozen=True)
class PolicySnapshot:
    book: str
    book_rev: int
    global_rev: int
    checked_at: int
    ceiling: str
    auto: str
    auto_preference: str | None
    paused: bool
    rules: tuple
    header_ranges: tuple
    append_tabs: tuple

    def mode(self, action):
        """Resolve an action against this exact policy observation and its timestamp."""
        mode, expires = {name: (value, expiry) for name, value, expiry in self.rules}.get(
            action, ("確認", 0))
        if mode == "禁止":
            return mode
        if (mode != "許可" or action in ALWAYS_REVIEWED or self.paused
                or (expires and expires <= self.checked_at)):
            return "確認"
        return "許可"


@dataclass(frozen=True)
class PolicyUpdated:
    snapshot: PolicySnapshot


@dataclass(frozen=True)
class PolicyConflict:
    current: PolicySnapshot


@dataclass(frozen=True)
class PolicyExpired:
    current: PolicySnapshot


class PolicyConflictError(Exception):
    pass


class PolicyExpiredError(Exception):
    pass


def states(action):
    return ("確認", "禁止") if action in ALWAYS_REVIEWED else STATES


def home():
    return Path.home() / ".spsheet-auto"


class Store:
    def __init__(self, path):
        # The review window waits for its sender thread before reusing this connection.
        self.db = sqlite3.connect(path, check_same_thread=False)
        try:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                version, = self.db.execute("PRAGMA user_version").fetchone()
                if version == 0:
                    self._migrate()
                    version = 1
                if version == 1:
                    self._migrate_disclosures()
                    version = 2
                if version == 2:
                    self._migrate_book_metadata()
                    version = 3
                if version == 3:
                    self._migrate_policy_and_attempts()
                    version = 4
                if version == 4:
                    self._migrate_v5()
                    version = 5
                elif version != 5:
                    raise sqlite3.DatabaseError("unsupported history version")
                if version == 5:
                    self._ensure_v4_reservation_tables()
                    self._ensure_publication_table()
        except BaseException:
            self.db.close()
            raise

    def _ensure_publication_table(self):
        self.db.execute("""CREATE TABLE IF NOT EXISTS publication_intents (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), project_id TEXT NOT NULL,
            project TEXT NOT NULL, scope TEXT NOT NULL, locator TEXT NOT NULL, digest TEXT NOT NULL,
            basis TEXT NOT NULL, state TEXT NOT NULL)""")
        # Older writers ignore this table; it only explains why an attempt stopped.
        self.db.execute("""CREATE TABLE IF NOT EXISTS attempt_reasons (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), reason TEXT NOT NULL)""")
        # Do not add a column to attempt_reasons: older writers use INSERT ... VALUES(?,?).
        self.db.execute("""CREATE TABLE IF NOT EXISTS attempt_stages (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), stage TEXT NOT NULL)""")

    def set_attempt_reason(self, attempt_id, reason, stage=None):
        """Best effort: a missing explanation must never change the result."""
        from .outcome import REASONS, STAGES
        if reason not in REASONS or (stage is not None and stage not in STAGES):
            return
        try:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO attempt_reasons VALUES(?,?)", (attempt_id, reason))
                if stage:
                    self.db.execute("INSERT OR REPLACE INTO attempt_stages VALUES(?,?)", (attempt_id, stage))
                else:
                    self.db.execute("DELETE FROM attempt_stages WHERE attempt_id=?", (attempt_id,))
        except sqlite3.Error:
            pass

    def attempt_stage(self, attempt_id):
        row = self.db.execute("SELECT stage FROM attempt_stages WHERE attempt_id=?", (attempt_id,)).fetchone()
        return row[0] if row else None

    def attempt_reason(self, attempt_id):
        row = self.db.execute("SELECT reason FROM attempt_reasons WHERE attempt_id=?", (attempt_id,)).fetchone()
        return row[0] if row else None

    def publication_receipt(self, attempt_id):
        return self.db.execute(
            "SELECT project,scope,locator,digest,state FROM publication_intents WHERE attempt_id=?",
            (attempt_id,)).fetchone()

    def _migrate(self):
        # Keep all DDL and the one-time reset in the same transaction.
        for table in (
            "rules (book TEXT, action TEXT, mode TEXT, expires INTEGER, PRIMARY KEY(book, action))",
            "managed (book TEXT, gid INTEGER, name TEXT, PRIMARY KEY(book, gid))",
            "jobs (digest TEXT PRIMARY KEY, book TEXT, created INTEGER, status TEXT, operations TEXT)",
            "reservations (digest TEXT PRIMARY KEY)",
            "headers (book TEXT, gid INTEGER, row INTEGER, first_col INTEGER, last_col INTEGER,"
            " PRIMARY KEY(book, gid, row, first_col, last_col))",
            "appends (book TEXT, gid INTEGER, PRIMARY KEY(book, gid))",
            "settings (name TEXT PRIMARY KEY, value INTEGER)",
        ):
            self.db.execute("CREATE TABLE IF NOT EXISTS " + table)
        self.db.execute("UPDATE rules SET mode='確認', expires=0 WHERE mode='許可'")
        self.db.execute("PRAGMA user_version=1")

    def _migrate_disclosures(self):
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS disclosures "
            "(book TEXT PRIMARY KEY, level TEXT NOT NULL CHECK(level IN ('limited','full')))"
        )
        self.db.execute("PRAGMA user_version=2")

    def _migrate_book_metadata(self):
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS books "
            "(book TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', updated INTEGER NOT NULL DEFAULT 0)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS disclosure_prefs "
            "(book TEXT PRIMARY KEY, auto_level TEXT NOT NULL CHECK(auto_level IN ('limited','full')))"
        )
        self.db.execute("PRAGMA user_version=3")

    def _migrate_policy_and_attempts(self):
        self.db.execute("CREATE TABLE policy_rev (book TEXT PRIMARY KEY, rev INTEGER NOT NULL)")
        self.db.execute("""INSERT INTO policy_rev
            SELECT book,0 FROM books UNION SELECT book,0 FROM rules UNION
            SELECT book,0 FROM disclosures UNION SELECT book,0 FROM headers UNION SELECT book,0 FROM appends""")
        self.db.execute("CREATE TABLE policy_global (id INTEGER PRIMARY KEY CHECK(id=1), rev INTEGER NOT NULL)")
        self.db.execute("INSERT INTO policy_global VALUES(1,0)")
        self.db.execute("""CREATE TABLE attempts (
            attempt_id TEXT PRIMARY KEY, request_ref TEXT, proposal_ref TEXT, book TEXT NOT NULL,
            created INTEGER NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL,
            selected_count INTEGER NOT NULL DEFAULT 0, unselected_count INTEGER NOT NULL DEFAULT 0,
            effect TEXT NOT NULL DEFAULT '', resolution TEXT NOT NULL DEFAULT ''
        )""")
        self.db.execute("CREATE INDEX attempts_book_created ON attempts(book,created DESC)")
        self.db.execute("PRAGMA user_version=4")

    def _migrate_v5(self):
        self.db.execute("PRAGMA user_version=5")

    def _ensure_v4_reservation_tables(self):
        # Preserve the legacy reservations row shape used by released writers.
        self.db.execute("""CREATE TABLE IF NOT EXISTS reservation_owners (
            digest TEXT PRIMARY KEY, owner_attempt TEXT NOT NULL, proposal_ref TEXT NOT NULL,
            selected_op_ids TEXT NOT NULL
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS append_reservations (
            semantic_key TEXT PRIMARY KEY, owner_attempt TEXT NOT NULL, proposal_ref TEXT NOT NULL,
            digest TEXT NOT NULL, selected_op_ids TEXT NOT NULL
        )""")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(append_reservations)")}
        if "book" not in columns:
            self.db.execute("ALTER TABLE append_reservations ADD COLUMN book TEXT")
            self.db.execute(
                "UPDATE append_reservations SET book=(SELECT book FROM attempts WHERE attempt_id=owner_attempt)"
            )
        self.db.execute("CREATE INDEX IF NOT EXISTS attempts_proposal ON attempts(proposal_ref)")
        self.db.execute("CREATE INDEX IF NOT EXISTS append_reservations_owner ON append_reservations(owner_attempt)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS legacy_job_aliases (
            legacy_digest TEXT PRIMARY KEY, canonical_digest TEXT NOT NULL, book TEXT NOT NULL,
            created INTEGER NOT NULL, reservation_owned INTEGER NOT NULL DEFAULT 1
        )""")
        alias_columns = {row[1] for row in self.db.execute("PRAGMA table_info(legacy_job_aliases)")}
        if "reservation_owned" not in alias_columns:
            self.db.execute("ALTER TABLE legacy_job_aliases ADD COLUMN reservation_owned INTEGER NOT NULL DEFAULT 0")
        self.db.execute("""CREATE TABLE IF NOT EXISTS gas_candidate_intents (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), candidate_id TEXT NOT NULL UNIQUE,
            candidate_digest TEXT NOT NULL, base_release_id TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('INTENT','EXPORTED','ABORTED')), created INTEGER NOT NULL
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS append_attempts (
            attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id), book TEXT NOT NULL,
            semantic_key TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(attempt_id,semantic_key)
        )""")
        self.db.execute("CREATE INDEX IF NOT EXISTS append_attempts_key_created "
                        "ON append_attempts(book,semantic_key,created DESC,attempt_id DESC)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS new_append_authorizations (
            prior_attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
            consumed_attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
            book TEXT NOT NULL, semantic_key TEXT NOT NULL, created INTEGER NOT NULL
        )""")
        self.db.execute("INSERT OR IGNORE INTO settings VALUES('v4_write_guard',0)")
        for table in ("rules", "headers", "appends", "disclosures", "disclosure_prefs"):
            for action in ("INSERT", "UPDATE", "DELETE"):
                self.db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS guard_v4_{table}_{action.lower()} BEFORE {action} ON {table} "
                    "WHEN CAST(COALESCE((SELECT value FROM settings WHERE name='v4_write_guard'),0) AS INTEGER)<>1 "
                    "BEGIN SELECT RAISE(ABORT,'policy update requires schema v4'); END"
                )
        self.db.execute("""CREATE TRIGGER IF NOT EXISTS guard_v4_paused_update BEFORE UPDATE ON settings
            WHEN (OLD.name='paused' OR NEW.name='paused') AND
                 CAST(COALESCE((SELECT value FROM settings WHERE name='v4_write_guard'),0) AS INTEGER)<>1
            BEGIN SELECT RAISE(ABORT,'policy update requires schema v4'); END""")
        self.db.execute("""CREATE TRIGGER IF NOT EXISTS guard_v4_paused_insert BEFORE INSERT ON settings
            WHEN NEW.name='paused' AND
                 CAST(COALESCE((SELECT value FROM settings WHERE name='v4_write_guard'),0) AS INTEGER)<>1
            BEGIN SELECT RAISE(ABORT,'policy update requires schema v4'); END""")

    def disclosure(self, book):
        row = self.db.execute("SELECT level FROM disclosures WHERE book=?", (book,)).fetchone()
        return row[0] if row else "limited"

    def auto_disclosure(self, book):
        """Default disclosure level used when structure reads run automatically (never above the limit)."""
        limit = self.disclosure(book)
        if limit != "full":
            return "limited"
        row = self.db.execute(
            "SELECT auto_level FROM disclosure_prefs WHERE book=?", (book,)
        ).fetchone()
        return row[0] if row else "limited"

    def book_title(self, book):
        row = self.db.execute("SELECT title FROM books WHERE book=?", (book,)).fetchone()
        return row[0] if row and row[0] else ""

    def book_titles(self):
        return {
            book: title
            for book, title in self.db.execute("SELECT book, title FROM books")
            if title
        }

    def register_book(self, book, title=""):
        with self.db:
            existing = self.db.execute("SELECT title FROM books WHERE book=?", (book,)).fetchone()
            resolved = title.strip() if isinstance(title, str) and title.strip() else (existing[0] if existing else "")
            self.db.execute(
                "INSERT OR REPLACE INTO books VALUES(?,?,?)",
                (book, resolved, int(time.time())),
            )

    def set_book_title(self, book, title):
        if not book or not isinstance(title, str) or not title.strip():
            return
        self.register_book(book, title.strip())

    def paused(self):
        return bool(self.db.execute("SELECT 1 FROM settings WHERE name='paused' AND value=1").fetchone())

    def set_paused(self, paused):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._set_policy_write_guard(True)
            value = int(bool(paused))
            old = self.db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()
            if not old or old[0] != value:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('paused',?)", (value,))
                self.db.execute("UPDATE policy_global SET rev=rev+1 WHERE id=1")
            self._set_policy_write_guard(False)

    def rules(self, book):
        return {action: (mode, expiry) for action, mode, expiry in self.db.execute(
            "SELECT action,mode,expires FROM rules WHERE book=?", (book,))}

    def mode(self, book, action):
        mode, expires = self.rules(book).get(action, ("確認", 0))
        if mode == "禁止":
            return mode
        if (mode != "許可" or action in ALWAYS_REVIEWED or self.paused()
                or (expires and expires <= time.time())):
            return "確認"
        return "許可"

    def update(self, book, changes, *, headers=None, append_ids=None, disclosure=None,
               auto_disclosure=None, title=None, expected_rev=None, expected_global_rev=None,
               _return_snapshot=False):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self._set_policy_write_guard(True)
            if expected_rev is not None:
                current_rev = self.policy_revision(book)
                global_rev = self.global_revision()
                if (current_rev, global_rev) != (expected_rev, expected_global_rev):
                    raise PolicyConflictError
                now = time.time()
                if any(mode == "許可" and expiry and expiry <= now for mode, expiry in changes.values()):
                    raise PolicyExpiredError
            before = self._policy_fingerprint(book)
            if disclosure is not None:
                if disclosure not in {"limited", "full"}:
                    raise ValueError("開示レベルを確認してください．")
                self.db.execute("INSERT OR REPLACE INTO disclosures VALUES(?,?)", (book, disclosure))
                if disclosure == "limited":
                    self.db.execute(
                        "INSERT OR REPLACE INTO disclosure_prefs VALUES(?,?)", (book, "limited")
                    )
            if auto_disclosure is not None:
                if auto_disclosure not in {"limited", "full"}:
                    raise ValueError("自動取得の開示レベルを確認してください．")
                limit = disclosure if disclosure is not None else self.disclosure(book)
                effective = "limited" if limit != "full" else auto_disclosure
                self.db.execute(
                    "INSERT OR REPLACE INTO disclosure_prefs VALUES(?,?)", (book, effective)
                )
            if isinstance(title, str) and title.strip():
                self.db.execute(
                    "INSERT OR REPLACE INTO books VALUES(?,?,?)", (book, title.strip(), int(time.time()))
                )
            for action, (mode, expiry) in changes.items():
                if action not in ACTIONS | READS or mode not in states(action):
                    raise ValueError("設定を確認してください．")
                self.db.execute("INSERT OR REPLACE INTO rules VALUES(?,?,?,?)",
                                (book, action, mode, expiry if mode == "許可" else 0))
            if headers is not None:
                self.db.execute("DELETE FROM headers WHERE book=?", (book,))
                for gid, row, first, last in set(headers):
                    if gid < 0 or row < 1 or first < 1 or last < first:
                        raise ValueError("見出しの範囲を確認してください．")
                    self.db.execute("INSERT INTO headers VALUES(?,?,?,?,?)", (book, gid, row, first, last))
            if append_ids is not None:
                self.db.execute("DELETE FROM appends WHERE book=?", (book,))
                for gid in set(append_ids):
                    if gid < 0:
                        raise ValueError("タブIDを確認してください．")
                    self.db.execute("INSERT INTO appends VALUES(?,?)", (book, gid))
            if before != self._policy_fingerprint(book):
                self.db.execute("INSERT INTO policy_rev VALUES(?,1) ON CONFLICT(book) DO UPDATE SET rev=rev+1", (book,))
            result = self._snapshot_policy(book) if _return_snapshot else None
            self._set_policy_write_guard(False)
        return result

    def _set_policy_write_guard(self, enabled):
        self.db.execute("UPDATE settings SET value=? WHERE name='v4_write_guard'", (int(enabled),))

    def policy_revision(self, book):
        row = self.db.execute("SELECT rev FROM policy_rev WHERE book=?", (book,)).fetchone()
        return row[0] if row else 0

    def global_revision(self):
        return self.db.execute("SELECT rev FROM policy_global WHERE id=1").fetchone()[0]

    def snapshot_policy(self, book, *, now=None):
        if self.db.in_transaction:
            return self._snapshot_policy(book, now=now)
        self.db.execute("BEGIN")
        try:
            result = self._snapshot_policy(book, now=now)
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def _snapshot_policy(self, book, *, now=None):
        now = int(time.time()) if now is None else int(now)
        ceiling = self.disclosure(book)
        row = self.db.execute("SELECT auto_level FROM disclosure_prefs WHERE book=?", (book,)).fetchone()
        preference = row[0] if row else None
        auto = "limited" if ceiling != "full" else preference or "limited"
        pause = bool(self.db.execute("SELECT 1 FROM settings WHERE name='paused' AND value=1").fetchone())
        return PolicySnapshot(
            book, self.policy_revision(book), self.global_revision(), now, ceiling, auto, preference,
            pause,
            tuple(sorted((action, mode, expires)
                         for action, (mode, expires) in self.rules(book).items())),
            tuple(sorted(self.headers(book))), tuple(sorted(self.append_ids(book))),
        )

    def compare_update(self, book, expected, dirty_fields, changes, **values):
        """Apply a management draft only against the exact policy revision it displayed."""
        if expected.book != book:
            raise ValueError("ブックを確認してください．")
        dirty_fields = set(dirty_fields)
        changes = changes if "rules" in dirty_fields or any(
            field.startswith("rules.") for field in dirty_fields
        ) else {}
        values = dict(values)
        if not dirty_fields.intersection({"headers", "scopes"}):
            values.pop("headers", None)
        if not dirty_fields.intersection({"append_tabs", "scopes"}):
            values.pop("append_ids", None)
        if not dirty_fields.intersection({"ceiling", "disclosure"}):
            values.pop("disclosure", None)
        if not dirty_fields.intersection({"auto", "auto_disclosure"}):
            values.pop("auto_disclosure", None)
        try:
            result = self.update(book, changes, expected_rev=expected.book_rev,
                                 expected_global_rev=expected.global_rev,
                                 _return_snapshot=True, **values)
        except PolicyConflictError:
            return PolicyConflict(self.snapshot_policy(book))
        except PolicyExpiredError:
            return PolicyExpired(self.snapshot_policy(book))
        return PolicyUpdated(result)

    def _policy_fingerprint(self, book):
        preference = self.db.execute(
            "SELECT auto_level FROM disclosure_prefs WHERE book=?", (book,)
        ).fetchone()
        return (
            tuple(sorted(self.rules(book).items())), self.disclosure(book),
            preference[0] if preference else None,
            tuple(sorted(self.headers(book))), tuple(sorted(self.append_ids(book))),
        )

    def start_attempt_dispatch(self, attempt_id, expected_state="REVIEW"):
        return self.transition_attempt(attempt_id, expected_state, "DISPATCHING")

    def create_attempt(self, book, action, *, request_ref=None, proposal_ref=None,
                       state="PREPARED", selected_count=0, unselected_count=0, in_transaction=False):
        if action not in {"read", "write", "gas", "release", "sheets_write", "pivot_create"} or state not in ATTEMPT_STATES:
            raise ValueError("試行の種類を確認してください．")
        if request_ref is not None and (not isinstance(request_ref, str) or not re.fullmatch(r"R-[0-9a-f]{32}", request_ref)):
            raise ValueError("依頼参照を確認してください．")
        if proposal_ref is not None and (not isinstance(proposal_ref, str) or not re.fullmatch(r"[0-9a-f]{64}", proposal_ref)):
            raise ValueError("提案参照を確認してください．")
        if any(type(value) is not int or value < 0 for value in (selected_count, unselected_count)):
            raise ValueError("選択件数を確認してください．")
        attempt_id = "att-" + secrets.token_hex(16)
        values = (attempt_id, request_ref, proposal_ref, book, int(time.time()), action, state,
                  int(selected_count), int(unselected_count), "", "")
        if in_transaction:
            self.db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
        else:
            with self.db:
                self.db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
        return attempt_id

    def transition_attempt(self, attempt_id, expected, state, *, effect=None, resolution=None):
        if state not in ATTEMPT_STATES or effect not in (None, *ATTEMPT_EFFECTS) or resolution not in (None, *ATTEMPT_RESOLUTIONS):
            raise ValueError("試行状態を確認してください．")
        with self.db:
            return self.db.execute(
                "UPDATE attempts SET state=?, effect=COALESCE(?,effect), resolution=COALESCE(?,resolution) "
                "WHERE attempt_id=? AND state=?",
                (state, effect, resolution, attempt_id, expected),
            ).rowcount == 1

    def update_attempt_selection(self, attempt_id, selected_count, unselected_count, expected_state="REVIEW"):
        if any(type(value) is not int or value < 0 for value in (selected_count, unselected_count)):
            raise ValueError("選択件数を確認してください．")
        with self.db:
            return self.db.execute(
                "UPDATE attempts SET selected_count=?,unselected_count=? WHERE attempt_id=? AND state=?",
                (selected_count, unselected_count, attempt_id, expected_state),
            ).rowcount == 1

    def attempt(self, attempt_id):
        return self.db.execute("SELECT attempt_id,request_ref,proposal_ref,book,created,action,state,"
                               "selected_count,unselected_count,effect,resolution FROM attempts WHERE attempt_id=?",
                               (attempt_id,)).fetchone()

    def create_gas_candidate_intent(self, attempt_id, job_digest, candidate_id, candidate_digest,
                                    base_release_id, selected_count, unselected_count):
        if (not isinstance(candidate_id, str) or not re.fullmatch(r"[0-9a-f]{32}", candidate_id)
                or not isinstance(candidate_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", candidate_digest)
                or not isinstance(base_release_id, str)
                or any(type(value) is not int or value < 0 for value in (selected_count, unselected_count))):
            raise ValueError("GAS候補の照合情報を確認してください．")
        with self.db:
            self.db.execute("INSERT INTO gas_candidate_intents "
                            "VALUES(?,?,?,?, 'INTENT', ?)",
                            (attempt_id, candidate_id, candidate_digest, base_release_id, int(time.time())))
            if not self.db.execute(
                    "UPDATE attempts SET state='DISPATCHING',selected_count=?,unselected_count=? "
                    "WHERE attempt_id=? AND action='gas' AND state='READY'",
                    (selected_count, unselected_count, attempt_id)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の試行状態を確認できません．")
            if not self.db.execute(
                    "UPDATE jobs SET status='候補出力中' WHERE digest=?", (job_digest,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の受付記録を確認できません．")

    def finish_gas_candidate_intent(self, attempt_id, job_digest):
        with self.db:
            if not self.db.execute(
                    "UPDATE gas_candidate_intents SET state='EXPORTED' "
                    "WHERE attempt_id=? AND state='INTENT'", (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の出力intentを確認できません．")
            if not self.db.execute(
                    "UPDATE attempts SET state='EXPORTED',effect='exported' "
                    "WHERE attempt_id=? AND action='gas' AND state='DISPATCHING'", (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の試行履歴を確定できません．")
            if not self.db.execute(
                    "UPDATE jobs SET status='候補出力済み' WHERE digest=?", (job_digest,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の受付履歴を確定できません．")

    def abort_gas_candidate_intent(self, attempt_id, job_digest):
        with self.db:
            if not self.db.execute(
                    "UPDATE gas_candidate_intents SET state='ABORTED' "
                    "WHERE attempt_id=? AND state='INTENT'", (attempt_id,)).rowcount:
                return False
            if not self.db.execute(
                    "UPDATE attempts SET state='REJECTED_NOT_APPLIED',effect='none' "
                    "WHERE attempt_id=? AND action='gas' AND state='DISPATCHING'", (attempt_id,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の試行履歴を確定できません．")
            if not self.db.execute(
                    "UPDATE jobs SET status='候補出力前に停止' WHERE digest=?", (job_digest,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の受付履歴を確定できません．")
            return True

    def gas_candidate_intent(self, attempt_id):
        return self.db.execute(
            "SELECT candidate_id,candidate_digest,base_release_id,state "
            "FROM gas_candidate_intents WHERE attempt_id=?", (attempt_id,)).fetchone()

    def unresolved_attempts(self, *, book=None, ref=None, limit=50, before=None):
        where, params = ["state IN ('DISPATCHING','UNKNOWN','HISTORY_PENDING','VISIBLE_UNCONFIRMED')"], []
        if book is not None:
            where.append("book=?")
            params.append(book)
        if ref is not None:
            where.append("(attempt_id=? OR request_ref=?)")
            params.extend((ref, ref))
        if before is not None:
            where.append("created<?")
            params.append(before)
        params.append(min(max(int(limit), 1), 200))
        return self.db.execute("SELECT attempt_id,request_ref,proposal_ref,book,created,action,state,"
                               "selected_count,unselected_count,effect,resolution FROM attempts WHERE "
                               + " AND ".join(where) + " ORDER BY created DESC,attempt_id DESC LIMIT ?", params).fetchall()

    def attempt_history_page(self, *, status_class=None, book=None, ref=None, cursor=None, limit=100):
        clauses, params = [], []
        if book is not None:
            clauses.append("book=?")
            params.append(book)
        if ref is not None:
            clauses.append("(attempt_id=? OR request_ref=? OR proposal_ref=?)")
            params.extend((ref, ref, ref))
        if status_class == "unresolved":
            clauses.append("state IN ('DISPATCHING','UNKNOWN','HISTORY_PENDING','VISIBLE_UNCONFIRMED')")
        elif status_class == "unresolved_or_failure":
            clauses.append("state IN ('DISPATCHING','UNKNOWN','HISTORY_PENDING','VISIBLE_UNCONFIRMED','REJECTED_NOT_APPLIED','ABORTED_PRE_SEND','DECLINED')")
        elif status_class == "applied":
            clauses.append("state IN ('APPLIED','EXPORTED','PUBLISHED')")
        elif status_class == "failure":
            clauses.append("state IN ('REJECTED_NOT_APPLIED','ABORTED_PRE_SEND','DECLINED')")
        if cursor is not None:
            created, attempt_id = cursor
            clauses.append("(created<? OR (created=? AND attempt_id<?))")
            params.extend((created, created, attempt_id))
        sql = "SELECT attempt_id,request_ref,proposal_ref,book,created,action,state,selected_count,unselected_count,effect,resolution FROM attempts"
        if clauses:
            sql += " WHERE " + " AND ".join(f"({clause})" for clause in clauses)
        sql += " ORDER BY created DESC,attempt_id DESC LIMIT ?"
        params.append(min(max(int(limit), 1), 200))
        return self.db.execute(sql, params).fetchall()

    def find_attempt(self, reference):
        return self.db.execute("SELECT attempt_id,request_ref,proposal_ref,book,created,action,state,"
                               "selected_count,unselected_count,effect,resolution FROM attempts "
                               "WHERE attempt_id=? OR request_ref=? ORDER BY created DESC LIMIT 1",
                               (reference, reference)).fetchone()

    def reserve_owned(self, digest, owner_attempt, proposal_ref, selected_op_ids,
                      append_key=None, *, book=None, legacy_append_key=None):
        """Claim digest and optional semantic append key; safe inside a caller transaction.

        Legacy digest rows without ownership metadata remain opaque blockers and are never
        adopted. A savepoint makes a conflicting append key leave no partial reservation.
        """
        if not all(isinstance(value, str) and value for value in (digest, owner_attempt, proposal_ref)):
            raise ValueError("予約参照を確認してください．")
        if append_key is not None and not re.fullmatch(r"append:v2:[0-9a-f]{64}", append_key):
            raise ValueError("追記予約キーを確認してください．")
        if legacy_append_key is not None and not re.fullmatch(r"append:v1:[0-9a-f]{64}", legacy_append_key):
            raise ValueError("旧追記予約キーを確認してください．")
        if isinstance(selected_op_ids, (str, bytes)):
            raise ValueError("選択操作IDを確認してください．")
        op_ids = tuple(selected_op_ids)
        if any(not isinstance(item, str) or not item for item in op_ids) or len(op_ids) != len(set(op_ids)):
            raise ValueError("選択操作IDを確認してください．")
        encoded = json.dumps(op_ids, ensure_ascii=False, separators=(",", ":"))
        self.db.execute("SAVEPOINT reserve_owned")
        try:
            row = self.db.execute("SELECT 1 FROM reservations WHERE digest=?", (digest,)).fetchone()
            owner = self.db.execute(
                "SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)
            ).fetchone()
            job = self.db.execute("SELECT 1 FROM jobs WHERE digest=?", (digest,)).fetchone()
            if ((row or job) and (owner is None or owner[0] != owner_attempt)):
                self.db.execute("ROLLBACK TO reserve_owned")
                self.db.execute("RELEASE reserve_owned")
                return False
            if not row:
                self.db.execute("INSERT INTO reservations VALUES(?)", (digest,))
            self.db.execute(
                "INSERT OR REPLACE INTO reservation_owners VALUES(?,?,?,?)",
                (digest, owner_attempt, proposal_ref, encoded),
            )
            if legacy_append_key is not None:
                legacy = self.db.execute(
                    "SELECT owner_attempt,book FROM append_reservations WHERE semantic_key=?",
                    (legacy_append_key,),
                ).fetchone()
                if legacy and legacy[0] != owner_attempt:
                    prior = self.db.execute(
                        "SELECT book,state,effect FROM attempts WHERE attempt_id=?", (legacy[0],)
                    ).fetchone()
                    if (legacy[1] is None or legacy[1] == book) and (
                            prior is None or prior[1] in
                            ("DISPATCHING", "UNKNOWN", "HISTORY_PENDING", "VISIBLE_UNCONFIRMED")
                            or prior[2] in ("unknown", "possibly_visible")):
                        self.db.execute("ROLLBACK TO reserve_owned")
                        self.db.execute("RELEASE reserve_owned")
                        return False
            if append_key is not None:
                existing = self.db.execute(
                    "SELECT owner_attempt FROM append_reservations WHERE semantic_key=?", (append_key,)
                ).fetchone()
                if existing and existing[0] != owner_attempt:
                    prior = self.db.execute(
                        "SELECT state,effect FROM attempts WHERE attempt_id=?", (existing[0],)
                    ).fetchone()
                    if (prior is None or prior[0] in
                            ("DISPATCHING", "UNKNOWN", "HISTORY_PENDING", "VISIBLE_UNCONFIRMED")
                            or prior[1] in ("unknown", "possibly_visible")):
                        self.db.execute("ROLLBACK TO reserve_owned")
                        self.db.execute("RELEASE reserve_owned")
                        return False
                self.db.execute(
                    "INSERT OR REPLACE INTO append_reservations "
                    "(semantic_key,owner_attempt,proposal_ref,digest,selected_op_ids,book) VALUES(?,?,?,?,?,?)",
                    (append_key, owner_attempt, proposal_ref, digest, encoded, book),
                )
            self.db.execute("RELEASE reserve_owned")
            return True
        except BaseException:
            self.db.execute("ROLLBACK TO reserve_owned")
            self.db.execute("RELEASE reserve_owned")
            raise

    def release_append_reservation(self, owner_attempt):
        """Release semantic append blockers only after the caller proves no external effect."""
        if self.db.in_transaction:
            return self.db.execute(
                "DELETE FROM append_reservations WHERE owner_attempt=?", (owner_attempt,)
            ).rowcount
        with self.db:
            return self.db.execute(
                "DELETE FROM append_reservations WHERE owner_attempt=?", (owner_attempt,)
            ).rowcount

    def release_owned_reservation(self, digest, owner_attempt):
        """Release one digest reservation only when the recorded attempt still owns it."""
        owner = self.db.execute(
            "SELECT owner_attempt FROM reservation_owners WHERE digest=?", (digest,)
        ).fetchone()
        if owner is None or owner[0] != owner_attempt:
            return False

        def release():
            self.db.execute("DELETE FROM reservations WHERE digest=?", (digest,))
            self.db.execute("DELETE FROM reservation_owners WHERE digest=?", (digest,))
            self.db.execute(
                "DELETE FROM append_reservations WHERE owner_attempt=? AND digest=?",
                (owner_attempt, digest),
            )
            return True

        if self.db.in_transaction:
            return release()
        with self.db:
            return release()

    def latest_attempt_for_proposal(self, proposal_ref):
        return self.db.execute("SELECT attempt_id,request_ref,proposal_ref,book,created,action,state,"
                               "selected_count,unselected_count,effect,resolution FROM attempts "
                               "WHERE proposal_ref=? ORDER BY created DESC,attempt_id DESC LIMIT 1",
                               (proposal_ref,)).fetchone()

    def headers(self, book):
        return set(self.db.execute("SELECT gid,row,first_col,last_col FROM headers WHERE book=?", (book,)))

    def allows_header(self, book, gid, row, first_col, last_col):
        return any(g == gid and r == row and left <= first_col <= last_col <= right
                   for g, r, left, right in self.headers(book))

    def append_ids(self, book):
        return {gid for gid, in self.db.execute("SELECT gid FROM appends WHERE book=?", (book,))}

    def allows_append(self, book, gid):
        return gid in self.append_ids(book)

    def log(self, book, status, operation, *, attempt_id=None):
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            (attempt_id or "read-" + secrets.token_hex(16), book, int(time.time()), status, operation))

    def history(self):
        return self.db.execute("SELECT created,book,status,operations FROM jobs ORDER BY rowid DESC LIMIT 200").fetchall()

    def history_page(self, *, status_class=None, book=None, ref=None, cursor=None, limit=100):
        # Exclude typed attempts before filtering and paging legacy evidence.
        clauses = [
            "NOT EXISTS (SELECT 1 FROM attempts WHERE attempt_id=jobs.digest OR proposal_ref=jobs.digest)",
            "NOT EXISTS (SELECT 1 FROM reservation_owners o JOIN attempts a ON a.attempt_id=o.owner_attempt "
            "WHERE o.digest=jobs.digest)",
        ]
        params = []
        if book is not None:
            clauses.append("book=?")
            params.append(book)
        if ref is not None:
            clauses.append("digest=?")
            params.append(ref)
        if status_class in LEGACY_HISTORY:
            statuses = LEGACY_HISTORY[status_class]
        elif status_class == "unresolved_or_failure":
            statuses = LEGACY_HISTORY["unresolved"] + LEGACY_HISTORY["failure"]
        else:
            statuses = ()
        if status_class in ("unresolved", "unresolved_or_failure", "failure", "applied"):
            clauses.append("status IN (" + ",".join("?" for _ in statuses) + ")")
            params.extend(statuses)
        if cursor is not None:
            created, digest = cursor
            clauses.append("(created<? OR (created=? AND digest<?))")
            params.extend((created, created, digest))
        sql = "SELECT created,book,status,operations,digest FROM jobs"
        if clauses:
            sql += " WHERE " + " AND ".join(f"({clause})" for clause in clauses)
        sql += " ORDER BY created DESC,digest DESC LIMIT ?"
        params.append(min(max(int(limit), 1), 200))
        return self.db.execute(sql, params).fetchall()


def runtime_database(folder):
    """Keep one stable DB path; v4 guards reject writes by older code paths."""
    return folder / "history.sqlite"


ERROR_LOG_LIMIT = 256 * 1024
GOOGLE_STATUS = frozenset({
    "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND",
    "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION",
    "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE",
    "DATA_LOSS", "UNAUTHENTICATED",
})


def record_error(exc, *, stage=None, attempt_id=None):
    """Keep where an unexpected exception came from, for the person who runs the executor.

    Only exception class names, HTTP status codes and code locations are written. Messages,
    arguments and local values can contain cell values, file names or API responses and are
    never recorded. The log lives in home(), which AI tools cannot read. Never raises.
    """
    import traceback
    from datetime import datetime, timezone

    try:
        lines = [datetime.now(timezone.utc).isoformat(timespec="seconds")]
        request = outcome.request_ref.get()
        if isinstance(request, str) and re.fullmatch(r"R-[0-9a-f]{32}", request):
            lines.append(f"  request={request}")
        if isinstance(attempt_id, str) and re.fullmatch(r"att-[0-9a-f]{32}", attempt_id):
            lines.append(f"  attempt={attempt_id}")
        if stage in outcome.STAGES:
            lines.append(f"  stage={stage}")
        seen = set()
        while exc is not None and id(exc) not in seen and len(seen) < 8:
            seen.add(id(exc))
            name = f"{type(exc).__module__}.{type(exc).__qualname__}"
            status = getattr(getattr(exc, "response", None), "status_code", None)
            error = getattr(exc, "error", None)
            # Google's status enum (e.g. INVALID_ARGUMENT) is API vocabulary, not request data.
            code = error.get("status") if isinstance(error, dict) else None
            code = code if isinstance(code, str) and code in GOOGLE_STATUS else ""
            lines.append(f"  {name}" + (f" HTTP {status}" if type(status) is int else "") + (f" {code}" if code else ""))
            for frame in traceback.extract_tb(exc.__traceback__)[-12:]:
                lines.append(f"    {Path(frame.filename).name}:{frame.lineno} {frame.name}")
            exc = exc.__cause__ or exc.__context__
        folder = home()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / "errors.log"
        if path.is_symlink() or folder.is_symlink():
            return
        if path.exists() and path.stat().st_size > ERROR_LOG_LIMIT:
            path.replace(folder / "errors.log.1")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as log:
            log.write("\n".join(lines) + "\n")
    except Exception:
        pass


class Busy(Exception):
    pass


@contextmanager
def exclusive(folder):
    # A separate empty SQLite file holds only the OS lock. Process death releases it.
    # No transaction on the actual history DB spans a dialog or a network call.
    with closing(sqlite3.connect(folder / "execution.lock", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise Busy from None
            raise
        yield


def run(callback, *, store_class=Store, manage=False, report=print):
    """Run one operation; only pre-callback failures prove no submission."""
    def verdict(status, *, reason=None, stage=None):
        if not manage and outcome.request_ref.get():
            return outcome.finish(outcome.Outcome(status, reason=reason, stage=stage))
        return outcome.RESULTS[status][0]

    issue = protection.warning()
    if issue:
        report(issue, file=sys.stderr)
        return verdict("rejected", reason="protection", stage="admission")
    callback_started = False
    try:
        folder = home()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with nullcontext() if manage else exclusive(folder):
            store = store_class(runtime_database(folder))
            with closing(store.db):
                callback_started = True
                return callback(store)
    except Busy as error:
        if not callback_started:
            report("別の依頼を処理中です．今回の依頼は実行していません．", file=sys.stderr)
            return verdict("busy")
        exc = error
        reason = "internal"
    except Exception as error:
        exc = error
        reason = outcome.reason_for(error)

    # An exception variable bound by 'except ... as exc' is cleared afterwards.
    # Retain a separate reference above so log failure cannot alter the verdict.
    stage = "execute" if callback_started else "history"
    record_error(exc, stage=stage)
    if callback_started:
        if not manage and outcome.request_ref.get() and (known := outcome.current.get()) is not None:
            return known.code
        report("処理を完了できません．結果を確認できないため，再実行せず履歴と対象を照合してください．",
               file=sys.stderr)
        return 1 if manage else verdict("unknown", reason=reason, stage=stage)
    report("処理は開始していません．設定・履歴または保存先を確認してください．", file=sys.stderr)
    return verdict("rejected", reason=reason, stage=stage)
