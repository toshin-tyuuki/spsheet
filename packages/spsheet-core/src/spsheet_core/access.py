"""Shared on-demand execution, permission storage and history. No Google calls here."""

import json
import math
import os
import re
import secrets
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from . import outcome, projects, protection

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
    "header": "指定した行範囲の値の取得",
    "cells": "任意のセルの値",
    "gas": "GASソースの共有",
}
STATES = ("確認", "許可", "禁止")
ALWAYS_REVIEWED = {"cells", "gas", "edit", "delete", "gas_edit"}
ATTEMPT_STATES = {
    "PREPARED",
    "REVIEW",
    "READY",
    "DISPATCHING",
    "APPLIED",
    "REJECTED_NOT_APPLIED",
    "UNKNOWN",
    "HISTORY_PENDING",
    "ABORTED_PRE_SEND",
    "NOOP",
    "DECLINED",
    "EXPORTED",
    "PRIVATE_STAGE",
    "VISIBLE_UNCONFIRMED",
    "PUBLISHED",
}
ATTEMPT_EFFECTS = {"", "none", "applied", "unknown", "exported", "published", "possibly_visible"}
ATTEMPT_RESOLUTIONS = {"", "unresolved", "verified_applied", "verified_not_applied", "manual_review"}
ATTEMPT_HISTORY = {
    "applied": ("APPLIED", "EXPORTED", "PUBLISHED"),
    "failure": ("REJECTED_NOT_APPLIED", "ABORTED_PRE_SEND", "DECLINED"),
    "unresolved": ("DISPATCHING", "UNKNOWN", "HISTORY_PENDING", "VISIBLE_UNCONFIRMED"),
}
ATTEMPTS = (
    "SELECT attempt_id,request_ref,proposal_ref,book,created,action,state,"
    "selected_count,unselected_count,effect,resolution FROM attempts"
)


def _effective_mode(action, mode, expires, paused, now):
    if mode == "禁止":
        return mode
    if mode != "許可" or action in ALWAYS_REVIEWED or paused or (expires and expires <= now):
        return "確認"
    return "許可"


# Written by _create_schema and by scripts/migrate_history.py. A database
# without it is legacy format and is refused until the migration has run.
MIGRATED_MARKER = "compat_migrated_v1"


def _auto_disclosure(preference):
    return "full" if preference == "full" else "limited"


@dataclass(frozen=True)
class PolicySnapshot:
    book: str
    book_rev: int
    global_rev: int
    checked_at: int
    auto: str
    auto_preference: str | None
    paused: bool
    rules: tuple
    header_ranges: tuple
    append_tabs: tuple

    def mode(self, action):
        """Resolve an action against this exact policy observation and its timestamp."""
        for name, mode, expires in self.rules:
            if name == action:
                return _effective_mode(action, mode, expires, self.paused, self.checked_at)
        return "確認"

    def rule_map(self):
        return {name: (mode, expiry) for name, mode, expiry in self.rules}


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


def _private_file(path):
    path = projects.direct(Path(path))
    try:
        info = path.stat()
    except FileNotFoundError:
        return path
    if stat.S_ISDIR(info.st_mode):
        raise IsADirectoryError(path)
    if info.st_nlink != 1:
        raise ValueError("保存先にハードリンクは使えません．")
    return path


HISTORY_VERSION = 8
# Pre-send cell values kept only to reconcile an unknown Sheets result. They
# are deleted as soon as the outcome is known; unresolved rows also expire
# after this retention so cell values do not accumulate in the history DB.
PRE_SEND_RETENTION_SECONDS = 90 * 24 * 60 * 60
PRE_SEND_MAX_BYTES = 1_000_000
# Plain pre-change values kept after an applied write so a person can undo
# it. Only existing-tab value/formula/note writes are recorded; the payload
# is {"v":1,"cells":[[gid,row,col,observed],...],"applied_digest":sha256hex}
# where observed holds at most one entered value (string/number/bool/formula)
# and/or a note. Rows expire after 7 days, the whole table is capped, and
# only APPLIED attempts may be read.
UNDO_RETENTION_SECONDS = 7 * 24 * 60 * 60
UNDO_MAX_BYTES = 1024 * 1024
UNDO_MAX_CELLS = 5000
UNDO_TOTAL_MAX_BYTES = 20 * 1024 * 1024

# Priors of undo attempts whose outcome is not known yet. Only their snapshot can settle those attempts.
UNRESOLVED_UNDO_PRIORS = (
    "SELECT l.prior_attempt_id FROM write_undo_links l JOIN attempts u ON u.attempt_id=l.undo_attempt_id "
    "WHERE u.state IN ('DISPATCHING','UNKNOWN')"
)
UNDO_VALUE_KEYS = ("stringValue", "numberValue", "boolValue", "formulaValue")


def undo_value_ok(value):
    """One entered value in the shape Sheets returns, or {} for a blank cell."""
    if not isinstance(value, dict) or len(value) > 1 or not set(value) <= set(UNDO_VALUE_KEYS):
        return False
    if not value:
        return True
    key, item = next(iter(value.items()))
    if key in ("stringValue", "formulaValue"):
        return isinstance(item, str)
    if key == "boolValue":
        return type(item) is bool
    return type(item) in (int, float) and math.isfinite(item)


def undo_cells(data):
    """The [gid, row, col, observed] list of a parsed undo payload; ValueError for any other shape."""
    if (
        not isinstance(data, dict)
        or set(data) != {"v", "cells", "applied_digest"}
        or type(data["v"]) is not int
        or data["v"] != 1
        or not isinstance(data["applied_digest"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", data["applied_digest"])
    ):
        raise ValueError
    cells = data["cells"]
    if not isinstance(cells, list) or not cells or len(cells) > UNDO_MAX_CELLS:
        raise ValueError
    seen = set()
    for item in cells:
        if not isinstance(item, list) or len(item) != 4:
            raise ValueError
        *position, observed = item
        if any(type(part) is not int or part < 0 for part in position) or tuple(position) in seen:
            raise ValueError
        seen.add(tuple(position))
        if (
            not isinstance(observed, dict)
            or not isinstance(observed.get("note", ""), str)
            or not undo_value_ok({key: value for key, value in observed.items() if key != "note"})
        ):
            raise ValueError
    return cells


def _undo_cell_count(payload):
    """Cell count of a valid undo payload, or None for any malformed shape."""
    try:
        return len(undo_cells(json.loads(payload)))
    except TypeError, ValueError, OverflowError:
        return None


def proposal_location(project, file):
    """Validate a proposal's (project, file name in its changes/); no path separators or links."""
    if not isinstance(file, str) or not file.endswith(".json"):
        raise ValueError("提案ファイルの名前を確認してください．")
    return projects.project_name(project), projects.component(file)


class UnsupportedHistory(sqlite3.DatabaseError):
    pass


def check_history(db, *, initialize=False):
    (version,) = db.execute("PRAGMA user_version").fetchone()
    if version == HISTORY_VERSION:
        return True
    if initialize and version == 0 and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        return False
    raise UnsupportedHistory(
        "履歴DBの形式に対応していません．DBを削除せず，scripts/migrate_history.py で移行してから再試行してください．"
    )


def _is_legacy_veto(digest, label):
    """A memberless veto row shaped like a pre-members Sheets fingerprint."""
    if not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
        return False
    if label in Store.READ_VETOES.values():
        return False
    if label:
        head, sep, rest = label.partition("：")
        if head == "GAS" and sep and "." in rest and "：" not in rest:
            return False
    return True


def reject_legacy_history(db):
    """Refuse a v7 database still in legacy format; migration fixes it in one shot."""
    present = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "disclosures" in present:
        raise UnsupportedHistory("履歴DBが旧形式です．scripts/migrate_history.py を実行してから再試行してください．")
    if (
        "settings" in present
        and db.execute("SELECT 1 FROM settings WHERE name GLOB 'header_tab_names:*' LIMIT 1").fetchone()
    ):
        raise UnsupportedHistory("履歴DBが旧形式です．scripts/migrate_history.py を実行してから再試行してください．")
    if (
        "settings" not in present
        or db.execute("SELECT 1 FROM settings WHERE name=? AND value=1", (MIGRATED_MARKER,)).fetchone()
    ):
        return
    legacy = db.execute("SELECT 1 FROM settings WHERE name GLOB 'auto_full_independent:*' LIMIT 1").fetchone()
    if not legacy and "disclosure_prefs" in present:
        legacy = db.execute("SELECT 1 FROM disclosure_prefs WHERE auto_level='full' LIMIT 1").fetchone()
    if not legacy:
        for table in ("append_reservations", "append_attempts", "new_append_authorizations"):
            if (
                table in present
                and db.execute(f"SELECT 1 FROM {table} WHERE semantic_key GLOB 'append:v2:*' LIMIT 1").fetchone()
            ):
                legacy = True
                break
    if not legacy and {"write_vetoes", "write_veto_labels", "write_veto_members"} <= present:
        for digest, label in db.execute(
            "SELECT v.digest,l.summary FROM write_vetoes v LEFT JOIN write_veto_labels l "
            "ON l.book=v.book AND l.digest=v.digest WHERE NOT EXISTS "
            "(SELECT 1 FROM write_veto_members m WHERE m.book=v.book AND m.digest=v.digest)"
        ):
            if _is_legacy_veto(digest, label):
                legacy = True
                break
    if legacy:
        raise UnsupportedHistory("履歴DBが旧形式です．scripts/migrate_history.py を実行してから再試行してください．")


@contextmanager
def read_history(store):
    if store is not None:
        yield store.db
        return
    folder = projects.direct(home())
    uri = _private_file(runtime_database(folder)).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        check_history(db)
        reject_legacy_history(db)
        yield db


class Store:
    def __init__(self, path):
        # The review window waits for its sender thread before reusing this connection.
        if os.fspath(path) != ":memory:":
            path = _private_file(path)
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        try:
            self.db.execute("PRAGMA foreign_keys = ON")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if not check_history(self.db, initialize=True):
                    self._create_schema()
                    self.db.execute(f"PRAGMA user_version={HISTORY_VERSION}")
                else:
                    reject_legacy_history(self.db)
                    # Existing files may predate the auxiliary tables in the
                    # schema. Only missing tables are created; rows stay intact.
                    # (Fresh files got them from _create_schema already.)
                    self._ensure_auxiliary_tables()
                    # Ordering index for history keyset paging. It is a derived
                    # structure created only when missing, so the DB version
                    # stays unchanged and older code can still open the file.
                    self.db.execute(
                        "CREATE INDEX IF NOT EXISTS attempts_created_attempt ON attempts(created DESC,attempt_id DESC)"
                    )
                    # Opening the DB is the natural cleanup point for expired
                    # or settled pre-send values, which would otherwise sit
                    # in the file until the next recorded send.
                    self._purge_pre_send_values(int(time.time()))
                    self._purge_undo_snapshots(int(time.time()))
        except BaseException:
            self.db.close()
            raise

    @contextmanager
    def reader(self):
        """A short-lived read-only Store on the same file, for a worker thread.

        ``self.db`` and its transaction state belong to the screen thread, which may close it at any time.
        """
        view = object.__new__(type(self))
        uri = _private_file(self.path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as view.db:
            yield view

    READ_VETOES = {"structure": "数式・設定の取得", "gas": "GASの共有"}

    def reject_read(self, book, kind):
        """A person rejected this kind of read for this file; the AI may not ask again until released.

        Kept with the change rejections (same tables as spsheet_write.engine.Store) so the
        dashboard lists and releases both the same way. A standing permission for the same read
        ends here too; otherwise releasing the rejection would silently bring it back.
        """
        if kind not in self.READ_VETOES:
            raise ValueError("却下する取得の種類を確認してください．")
        digest = f"read:{kind}"
        with self.policy_write():
            self.db.execute("INSERT OR IGNORE INTO write_vetoes VALUES(?,?,?)", (book, digest, int(time.time())))
            self.db.execute(
                "INSERT OR IGNORE INTO write_veto_labels VALUES(?,?,?)", (book, digest, self.READ_VETOES[kind])
            )
            if self.db.execute(
                "UPDATE rules SET mode='確認',expires=0 WHERE book=? AND action=? AND mode='許可'", (book, kind)
            ).rowcount:
                self._bump_policy(book)

    # Single source for the auxiliary table definitions. Fresh databases
    # execute them via _create_schema; existing v7 files only gain tables
    # that are missing, via the IF NOT EXISTS form derived from this text.
    AUXILIARY_DDL = (
        """CREATE TABLE write_vetoes (
            book TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL,
            PRIMARY KEY(book, digest))""",
        """CREATE TABLE write_veto_labels (
            book TEXT NOT NULL, digest TEXT NOT NULL, summary TEXT NOT NULL,
            PRIMARY KEY(book, digest))""",
        """CREATE TABLE write_veto_members (
            book TEXT NOT NULL, digest TEXT NOT NULL, member TEXT NOT NULL,
            PRIMARY KEY(book, digest, member))""",
        """CREATE TABLE retry_attempts (
            digest TEXT PRIMARY KEY, proposal_digest TEXT NOT NULL, created INTEGER NOT NULL)""",
        """CREATE TABLE write_attempt_pre_values (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), book TEXT NOT NULL,
            captured INTEGER NOT NULL, payload TEXT NOT NULL)""",
        """CREATE TABLE attempt_proposals (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
            project TEXT NOT NULL, file TEXT NOT NULL)""",
        """CREATE TABLE write_attempt_undo_snapshots (
            attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), book TEXT NOT NULL,
            captured INTEGER NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL,
            cell_count INTEGER NOT NULL)""",
        """CREATE TABLE write_undo_links (
            prior_attempt_id TEXT NOT NULL, undo_attempt_id TEXT PRIMARY KEY,
            created INTEGER NOT NULL)""",
    )

    def _ensure_auxiliary_tables(self):
        for sql in self.AUXILIARY_DDL:
            self.db.execute(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))

    def list_vetoes(self, book):
        """Return opaque rejection identifiers and timestamps for the human dashboard."""
        return self.db.execute(
            "SELECT digest,created FROM write_vetoes WHERE book=? ORDER BY created DESC,digest", (book,)
        ).fetchall()

    def veto_labels(self, book):
        return dict(self.db.execute("SELECT digest,summary FROM write_veto_labels WHERE book=?", (book,)))

    def restore_veto(self, book, digest):
        """Release exactly the chosen rejection, without sending any operation."""
        with self.db:
            self.db.execute("DELETE FROM write_veto_labels WHERE book=? AND digest=?", (book, digest))
            self.db.execute("DELETE FROM write_veto_members WHERE book=? AND digest=?", (book, digest))
            return bool(self.db.execute("DELETE FROM write_vetoes WHERE book=? AND digest=?", (book, digest)).rowcount)

    def read_vetoed(self, book, kind):
        return bool(
            self.db.execute("SELECT 1 FROM write_vetoes WHERE book=? AND digest=?", (book, f"read:{kind}")).fetchone()
        )

    def set_attempt_reason(self, attempt_id, reason, stage=None):
        """Best effort: a missing explanation must never change the result."""
        if reason not in outcome.REASONS or (stage is not None and stage not in outcome.STAGES):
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

    def _purge_pre_send_values(self, now):
        self.db.execute(
            "DELETE FROM write_attempt_pre_values WHERE captured<? OR attempt_id NOT IN "
            "(SELECT attempt_id FROM attempts WHERE state IN ('DISPATCHING','UNKNOWN'))",
            (now - PRE_SEND_RETENTION_SECONDS,),
        )

    def record_pre_send_values(self, attempt_id, book, payload, *, captured=None):
        """Store pre-send values for one attempt; safe inside a caller transaction.

        Rows for settled attempts and rows past the retention period are
        purged first. Oversized or malformed payloads store nothing.
        """
        if (
            not isinstance(attempt_id, str)
            or not attempt_id
            or not isinstance(book, str)
            or not book
            or not isinstance(payload, str)
            or not payload
            or len(payload.encode("utf-8")) > PRE_SEND_MAX_BYTES
        ):
            return False
        now = int(time.time() if captured is None else captured)
        with nullcontext() if self.db.in_transaction else self.db:
            self._purge_pre_send_values(now)
            self.db.execute(
                "INSERT OR REPLACE INTO write_attempt_pre_values VALUES(?,?,?,?)", (attempt_id, book, now, payload)
            )
        return True

    def pre_send_values(self, attempt_id):
        """Parsed pre-send payload for an unresolved attempt, or None.

        Expired or unparsable rows count as absent (the caller falls back to
        the two-value comparison and a human decision).
        """
        row = self.db.execute(
            "SELECT captured,payload FROM write_attempt_pre_values WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if not row:
            return None
        if row[0] < int(time.time()) - PRE_SEND_RETENTION_SECONDS:
            # Expired rows are deleted on sight, not left for the next record.
            try:
                with nullcontext() if self.db.in_transaction else self.db:
                    self.db.execute("DELETE FROM write_attempt_pre_values WHERE attempt_id=?", (attempt_id,))
            except sqlite3.Error:
                pass
            return None
        try:
            payload = json.loads(row[1])
        except TypeError, ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def delete_pre_send_values(self, attempt_id):
        """Drop pre-send values once the outcome is known; caller-transaction safe."""
        with nullcontext() if self.db.in_transaction else self.db:
            return bool(
                self.db.execute("DELETE FROM write_attempt_pre_values WHERE attempt_id=?", (attempt_id,)).rowcount
            )

    def _purge_undo_snapshots(self, now):
        # A row captured exactly one retention period ago has expired.
        self.db.execute(
            f"DELETE FROM write_attempt_undo_snapshots WHERE captured<=? AND attempt_id NOT IN ({UNRESOLVED_UNDO_PRIORS})",
            (now - UNDO_RETENTION_SECONDS,),
        )

    def record_undo_snapshot(self, attempt_id, book, payload, *, captured=None):
        """Store one attempt's pre-change cells for undo; caller-transaction safe.

        The payload is the JSON contract described at UNDO_RETENTION_SECONDS.
        Malformed, oversized or book-mismatched payloads store nothing and
        return False. Expired rows are purged first; when the table then
        exceeds its total cap the oldest other snapshots are evicted (the
        row just recorded is never evicted by its own insert). A missing
        attempt raises sqlite3.IntegrityError through the foreign key, like
        record_pre_send_values, so senders can savepoint around it.
        """
        if (
            not isinstance(attempt_id, str)
            or not attempt_id
            or not isinstance(book, str)
            or not book
            or not isinstance(payload, str)
            or not payload
        ):
            return False
        try:
            size = len(payload.encode("utf-8"))
        except UnicodeEncodeError:
            return False
        if size > UNDO_MAX_BYTES:
            return False
        cells = _undo_cell_count(payload)
        if cells is None:
            return False
        owner = self.db.execute("SELECT book FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if owner is not None and owner[0] != book:
            return False
        now = int(time.time() if captured is None else captured)
        with nullcontext() if self.db.in_transaction else self.db:
            self._purge_undo_snapshots(now)
            self.db.execute(
                "INSERT OR REPLACE INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
                (attempt_id, book, now, payload, size, cells),
            )
            (total,) = self.db.execute("SELECT COALESCE(SUM(size),0) FROM write_attempt_undo_snapshots").fetchone()
            excess = total - UNDO_TOTAL_MAX_BYTES
            if excess > 0:
                evict = []
                cursor = self.db.execute(
                    "SELECT attempt_id,size FROM write_attempt_undo_snapshots "
                    f"WHERE attempt_id<>? AND attempt_id NOT IN ({UNRESOLVED_UNDO_PRIORS}) "
                    "ORDER BY captured ASC,attempt_id ASC",
                    (attempt_id,),
                )
                try:
                    for old_id, old_size in cursor:
                        if excess <= 0:
                            break
                        evict.append((old_id,))
                        excess -= old_size
                finally:
                    cursor.close()
                self.db.executemany("DELETE FROM write_attempt_undo_snapshots WHERE attempt_id=?", evict)
        return True

    def undo_snapshot(self, attempt_id):
        """Parsed undo payload for an APPLIED attempt of its recorded book, or None.

        Read-only, so a screen asking about a row never waits for another
        writer. Expired rows are never returned; they are deleted when the DB
        is opened or a snapshot is recorded. Attempts in any other state, book
        mismatches and malformed rows read as absent; their rows are left for
        delete_undo_snapshot, expiry or total-cap eviction.
        """
        if not isinstance(attempt_id, str) or not attempt_id:
            return None
        cutoff = int(time.time()) - UNDO_RETENTION_SECONDS
        row = self.db.execute(
            "SELECT s.book,s.payload,s.captured,a.book FROM write_attempt_undo_snapshots s "
            "JOIN attempts a ON a.attempt_id=s.attempt_id "
            "WHERE s.attempt_id=? AND a.state='APPLIED' "
            f"AND (s.captured>? OR s.attempt_id IN ({UNRESOLVED_UNDO_PRIORS}))",
            (attempt_id, cutoff),
        ).fetchone()
        if not row or row[0] != row[3] or type(row[2]) is not int or _undo_cell_count(row[1]) is None:
            return None
        return json.loads(row[1])

    def has_undo_snapshot(self, attempt_id):
        """Whether an unexpired record exists, usable for undo or not. Read-only."""
        return bool(
            self.db.execute(
                "SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=? "
                f"AND (captured>? OR attempt_id IN ({UNRESOLVED_UNDO_PRIORS}))",
                (attempt_id, int(time.time()) - UNDO_RETENTION_SECONDS),
            ).fetchone()
        )

    def undo_unresolved(self, attempt_id):
        """Whether an undo of this attempt was sent and its outcome is not known. Read-only."""
        return bool(self.db.execute(f"SELECT 1 WHERE ? IN ({UNRESOLVED_UNDO_PRIORS})", (attempt_id,)).fetchone())

    def delete_undo_snapshot(self, attempt_id):
        """Drop one undo snapshot (not-applied confirmed, undo done, or manual).

        Caller-transaction safe, like delete_pre_send_values. Returns True
        only when a row was present.
        """
        if not isinstance(attempt_id, str) or not attempt_id:
            return False
        with nullcontext() if self.db.in_transaction else self.db:
            return bool(
                self.db.execute("DELETE FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt_id,)).rowcount
            )

    def publication_receipt(self, attempt_id):
        return self.db.execute(
            "SELECT project,scope,locator,digest,state FROM publication_intents WHERE attempt_id=?", (attempt_id,)
        ).fetchone()

    def _create_schema(self):
        for sql in (
            """CREATE TABLE rules (
                book TEXT, action TEXT, mode TEXT, expires INTEGER, PRIMARY KEY(book,action))""",
            "CREATE TABLE managed (book TEXT,gid INTEGER,name TEXT,PRIMARY KEY(book,gid))",
            """CREATE TABLE jobs (
                digest TEXT PRIMARY KEY, book TEXT, created INTEGER, status TEXT, operations TEXT)""",
            "CREATE TABLE reservations (digest TEXT PRIMARY KEY)",
            """CREATE TABLE headers (
                book TEXT, gid INTEGER, row INTEGER, first_col INTEGER, last_col INTEGER,
                PRIMARY KEY(book,gid,row,first_col,last_col))""",
            "CREATE TABLE appends (book TEXT,gid INTEGER,PRIMARY KEY(book,gid))",
            "CREATE TABLE settings (name TEXT PRIMARY KEY,value INTEGER)",
            """CREATE TABLE books (
                book TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
                updated INTEGER NOT NULL DEFAULT 0)""",
            """CREATE TABLE disclosure_prefs (
                book TEXT PRIMARY KEY, auto_level TEXT NOT NULL CHECK(auto_level IN ('limited','full')))""",
            "CREATE TABLE policy_rev (book TEXT PRIMARY KEY,rev INTEGER NOT NULL)",
            "CREATE TABLE policy_global (id INTEGER PRIMARY KEY CHECK(id=1),rev INTEGER NOT NULL)",
            """CREATE TABLE attempts (
                attempt_id TEXT PRIMARY KEY, request_ref TEXT, proposal_ref TEXT, book TEXT NOT NULL,
                created INTEGER NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL,
                selected_count INTEGER NOT NULL DEFAULT 0, unselected_count INTEGER NOT NULL DEFAULT 0,
                effect TEXT NOT NULL DEFAULT '', resolution TEXT NOT NULL DEFAULT '')""",
            "CREATE INDEX attempts_book_created ON attempts(book,created DESC)",
            "CREATE INDEX attempts_created_attempt ON attempts(created DESC,attempt_id DESC)",
            """CREATE TABLE reservation_owners (
                digest TEXT PRIMARY KEY, owner_attempt TEXT NOT NULL, proposal_ref TEXT NOT NULL,
                selected_op_ids TEXT NOT NULL)""",
            """CREATE TABLE append_reservations (
                semantic_key TEXT PRIMARY KEY, owner_attempt TEXT NOT NULL, proposal_ref TEXT NOT NULL,
                digest TEXT NOT NULL, selected_op_ids TEXT NOT NULL, book TEXT)""",
            "CREATE INDEX attempts_proposal ON attempts(proposal_ref)",
            "CREATE INDEX append_reservations_owner ON append_reservations(owner_attempt)",
            """CREATE TABLE gas_candidate_intents (
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
                candidate_id TEXT NOT NULL UNIQUE, candidate_digest TEXT NOT NULL,
                base_release_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('INTENT','EXPORTED','ABORTED')),
                created INTEGER NOT NULL)""",
            """CREATE TABLE append_attempts (
                attempt_id TEXT NOT NULL REFERENCES attempts(attempt_id), book TEXT NOT NULL,
                semantic_key TEXT NOT NULL, created INTEGER NOT NULL,
                PRIMARY KEY(attempt_id,semantic_key))""",
            "CREATE INDEX append_attempts_key_created ON append_attempts(book,semantic_key,created DESC,attempt_id DESC)",
            """CREATE TABLE new_append_authorizations (
                prior_attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id),
                consumed_attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
                book TEXT NOT NULL, semantic_key TEXT NOT NULL, created INTEGER NOT NULL)""",
            """CREATE TABLE publication_intents (
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), project_id TEXT NOT NULL,
                project TEXT NOT NULL, scope TEXT NOT NULL, locator TEXT NOT NULL, digest TEXT NOT NULL,
                basis TEXT NOT NULL, state TEXT NOT NULL)""",
            """CREATE TABLE attempt_reasons (
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), reason TEXT NOT NULL)""",
            """CREATE TABLE attempt_stages (
                attempt_id TEXT PRIMARY KEY REFERENCES attempts(attempt_id), stage TEXT NOT NULL)""",
            *self.AUXILIARY_DDL,
        ):
            self.db.execute(sql)
        self.db.execute("INSERT INTO policy_global VALUES(1,0)")
        self.db.execute("INSERT INTO settings VALUES(?,1)", (MIGRATED_MARKER,))

    def _auto_preference(self, book):
        row = self.db.execute("SELECT auto_level FROM disclosure_prefs WHERE book=?", (book,)).fetchone()
        return row[0] if row else None

    def auto_disclosure(self, book):
        return _auto_disclosure(self._auto_preference(book))

    def book_title(self, book):
        row = self.db.execute("SELECT title FROM books WHERE book=?", (book,)).fetchone()
        return row[0] if row and row[0] else ""

    def book_titles(self):
        return {book: title for book, title in self.db.execute("SELECT book, title FROM books") if title}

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

    @contextmanager
    def policy_write(self):
        """Exclude every other writer of this database until the block ends."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def set_paused(self, paused):
        with self.policy_write():
            value = int(bool(paused))
            old = self.db.execute("SELECT value FROM settings WHERE name='paused'").fetchone()
            if not old or old[0] != value:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('paused',?)", (value,))
                self.db.execute("UPDATE policy_global SET rev=rev+1 WHERE id=1")

    def rules(self, book):
        return {
            action: (mode, expiry)
            for action, mode, expiry in self.db.execute("SELECT action,mode,expires FROM rules WHERE book=?", (book,))
        }

    def mode(self, book, action):
        # Read the live rule and pause flag together, without loading every rule.
        row = self.db.execute(
            "SELECT mode,expires,EXISTS(SELECT 1 FROM settings WHERE name='paused' AND value=1) "
            "FROM rules WHERE book=? AND action=?",
            (book, action),
        ).fetchone()
        return _effective_mode(action, *row, time.time()) if row else "確認"

    def update(
        self,
        book,
        changes,
        *,
        headers=None,
        append_ids=None,
        auto_disclosure=None,
        title=None,
        expected_rev=None,
        expected_global_rev=None,
        _return_snapshot=False,
    ):
        with self.policy_write():
            if expected_rev is not None:
                current_rev = self.policy_revision(book)
                global_rev = self.global_revision()
                if (current_rev, global_rev) != (expected_rev, expected_global_rev):
                    raise PolicyConflictError
                now = time.time()
                if any(mode == "許可" and expiry and expiry <= now for mode, expiry in changes.values()):
                    raise PolicyExpiredError
            before = self._policy_fields(book)
            if auto_disclosure is not None and auto_disclosure not in {"limited", "full"}:
                raise ValueError("自動承認する内容の設定を確認してください．")
            if auto_disclosure is not None:
                # Stored as chosen: the preference is the effective value.
                self.db.execute("INSERT OR REPLACE INTO disclosure_prefs VALUES(?,?)", (book, auto_disclosure))
            if isinstance(title, str) and title.strip():
                self.db.execute("INSERT OR REPLACE INTO books VALUES(?,?,?)", (book, title.strip(), int(time.time())))
            for action, (mode, expiry) in changes.items():
                if action not in ACTIONS | READS or mode not in states(action):
                    raise ValueError("設定を確認してください．")
                self.db.execute(
                    "INSERT OR REPLACE INTO rules VALUES(?,?,?,?)",
                    (book, action, mode, expiry if mode == "許可" else 0),
                )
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
            after = self._policy_fields(book)
            if before != after:
                self._bump_policy(book)
            if _return_snapshot:
                return self._snapshot_policy(book, fields=after)

    def _bump_policy(self, book):
        self.db.execute("INSERT INTO policy_rev VALUES(?,1) ON CONFLICT(book) DO UPDATE SET rev=rev+1", (book,))

    def policy_revision(self, book):
        row = self.db.execute("SELECT rev FROM policy_rev WHERE book=?", (book,)).fetchone()
        return row[0] if row else 0

    def global_revision(self):
        return self.db.execute("SELECT rev FROM policy_global WHERE id=1").fetchone()[0]

    def snapshot_policy(self, book, *, now=None):
        if self.db.in_transaction:
            return self._snapshot_policy(book, now=now)
        with self.db:
            self.db.execute("BEGIN")
            return self._snapshot_policy(book, now=now)

    def _policy_fields(self, book):
        # Canonical values for both revision comparisons and the committed snapshot.
        return (
            self._auto_preference(book),
            tuple(sorted((action, mode, expires) for action, (mode, expires) in self.rules(book).items())),
            tuple(sorted(self.headers(book))),
            tuple(sorted(self.append_ids(book))),
        )

    def _snapshot_policy(self, book, *, now=None, fields=None):
        now = int(time.time() if now is None else now)
        preference, rules, headers, appends = fields or self._policy_fields(book)
        auto = _auto_disclosure(preference)
        return PolicySnapshot(
            book,
            self.policy_revision(book),
            self.global_revision(),
            now,
            auto,
            preference,
            self.paused(),
            rules,
            headers,
            appends,
        )

    # The only values a draft may change, named as in update(). A key absent
    # from a draft is unchanged; an empty headers/append_ids set clears all.
    DRAFT_VALUES = ("rules", "headers", "append_ids", "auto_disclosure")

    def compare_update(self, book, expected, *, rules=None, headers=None, append_ids=None, auto_disclosure=None):
        """Apply only the supplied values against the exact revision displayed.

        Keywords left as None keep the stored value; an empty headers or
        append_ids collection explicitly clears every registration.
        """
        if expected.book != book:
            raise ValueError("ブックを確認してください．")
        try:
            result = self.update(
                book,
                rules or {},
                headers=headers,
                append_ids=append_ids,
                auto_disclosure=auto_disclosure,
                expected_rev=expected.book_rev,
                expected_global_rev=expected.global_rev,
                _return_snapshot=True,
            )
        except PolicyConflictError:
            return PolicyConflict(self.snapshot_policy(book))
        except PolicyExpiredError:
            return PolicyExpired(self.snapshot_policy(book))
        return PolicyUpdated(result)

    def apply_draft(self, book, draft, *, expected=None):
        """Save the edit-start snapshot ("base") together with its changed values.

        Editor saves carry both in the draft; a write-review grant passes the
        snapshot it froze at review time as ``expected`` instead. Only keys
        present in the draft change.
        """
        if not isinstance(draft, dict) or set(draft) - {"base", *self.DRAFT_VALUES}:
            raise ValueError("保存する設定を確認してください．")
        base = draft.get("base") or expected
        if base is None:
            raise ValueError("保存する設定の版を確認できません．")
        return self.compare_update(book, base, **{key: draft[key] for key in self.DRAFT_VALUES if key in draft})

    def create_attempt(
        self,
        book,
        action,
        *,
        request_ref=None,
        proposal_ref=None,
        state="PREPARED",
        selected_count=0,
        unselected_count=0,
        in_transaction=False,
        proposal_file=None,
    ):
        if proposal_file is not None:
            proposal_file = proposal_location(*proposal_file)
        if (
            action not in {"read", "write", "gas", "release", "sheets_write", "pivot_create"}
            or state not in ATTEMPT_STATES
        ):
            raise ValueError("依頼の種類を確認してください．")
        if request_ref is not None and (
            not isinstance(request_ref, str) or not re.fullmatch(r"R-[0-9a-f]{32}", request_ref)
        ):
            raise ValueError("依頼参照を確認してください．")
        if proposal_ref is not None and (
            not isinstance(proposal_ref, str) or not re.fullmatch(r"[0-9a-f]{64}", proposal_ref)
        ):
            raise ValueError("提案参照を確認してください．")
        if any(type(value) is not int or value < 0 for value in (selected_count, unselected_count)):
            raise ValueError("選択件数を確認してください．")
        attempt_id = "att-" + secrets.token_hex(16)
        values = (
            attempt_id,
            request_ref,
            proposal_ref,
            book,
            int(time.time()),
            action,
            state,
            int(selected_count),
            int(unselected_count),
            "",
            "",
        )
        with nullcontext() if in_transaction else self.db:
            self.db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
            if proposal_file is not None:
                self.db.execute("INSERT INTO attempt_proposals VALUES(?,?,?)", (attempt_id, *proposal_file))
        return attempt_id

    def attempt_proposal(self, attempt_id):
        """(project, file name) of the proposal recorded with the attempt, or None."""
        return self.db.execute(
            "SELECT project,file FROM attempt_proposals WHERE attempt_id=?", (attempt_id,)
        ).fetchone()

    def transition_attempt(self, attempt_id, expected, state, *, effect=None, resolution=None):
        if (
            state not in ATTEMPT_STATES
            or effect not in (None, *ATTEMPT_EFFECTS)
            or resolution not in (None, *ATTEMPT_RESOLUTIONS)
        ):
            raise ValueError("依頼の状態を確認してください．")
        with self.db:
            return (
                self.db.execute(
                    "UPDATE attempts SET state=?, effect=COALESCE(?,effect), resolution=COALESCE(?,resolution) "
                    "WHERE attempt_id=? AND state=?",
                    (state, effect, resolution, attempt_id, expected),
                ).rowcount
                == 1
            )

    def update_attempt_selection(self, attempt_id, selected_count, unselected_count, expected_state="REVIEW"):
        if any(type(value) is not int or value < 0 for value in (selected_count, unselected_count)):
            raise ValueError("選択件数を確認してください．")
        with self.db:
            return (
                self.db.execute(
                    "UPDATE attempts SET selected_count=?,unselected_count=? WHERE attempt_id=? AND state=?",
                    (selected_count, unselected_count, attempt_id, expected_state),
                ).rowcount
                == 1
            )

    def attempt(self, attempt_id):
        return self.db.execute(ATTEMPTS + " WHERE attempt_id=?", (attempt_id,)).fetchone()

    def create_gas_candidate_intent(
        self,
        attempt_id,
        job_digest,
        candidate_id,
        candidate_digest,
        base_release_id,
        selected_count,
        unselected_count,
        *,
        check_veto=None,
    ):
        if (
            not isinstance(candidate_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", candidate_id)
            or not isinstance(candidate_digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", candidate_digest)
            or not isinstance(base_release_id, str)
            or any(type(value) is not int or value < 0 for value in (selected_count, unselected_count))
        ):
            raise ValueError("GAS候補の照合情報を確認してください．")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if check_veto is not None:
                check_veto()
            self.db.execute(
                "INSERT INTO gas_candidate_intents VALUES(?,?,?,?, 'INTENT', ?)",
                (attempt_id, candidate_id, candidate_digest, base_release_id, int(time.time())),
            )
            if not self.db.execute(
                "UPDATE attempts SET state='DISPATCHING',selected_count=?,unselected_count=? "
                "WHERE attempt_id=? AND action='gas' AND state='READY'",
                (selected_count, unselected_count, attempt_id),
            ).rowcount:
                raise sqlite3.DatabaseError("GAS候補の依頼の状態を確認できません．")
            if not self.db.execute("UPDATE jobs SET status='候補出力中' WHERE digest=?", (job_digest,)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の受付記録を確認できません．")

    def finish_gas_candidate_intent(self, attempt_id, job_digest):
        self._resolve_candidate(attempt_id, job_digest, exported=True)

    def abort_gas_candidate_intent(self, attempt_id, job_digest):
        return self._resolve_candidate(attempt_id, job_digest, exported=False)

    def _resolve_candidate(self, attempt_id, job_digest, *, exported):
        if exported:
            intent, state, effect, status = "EXPORTED", "EXPORTED", "exported", "候補出力済み"
        else:
            intent, state, effect, status = "ABORTED", "REJECTED_NOT_APPLIED", "none", "候補出力前に停止"
        with self.db:
            if not self.db.execute(
                "UPDATE gas_candidate_intents SET state=? WHERE attempt_id=? AND state='INTENT'", (intent, attempt_id)
            ).rowcount:
                if not exported:
                    return False
                raise sqlite3.DatabaseError("GAS候補の出力intentを確認できません．")
            if not self.db.execute(
                "UPDATE attempts SET state=?,effect=? WHERE attempt_id=? AND action='gas' AND state='DISPATCHING'",
                (state, effect, attempt_id),
            ).rowcount:
                raise sqlite3.DatabaseError("GAS候補の依頼の記録を確定できません．")
            if not self.db.execute("UPDATE jobs SET status=? WHERE digest=?", (status, job_digest)).rowcount:
                raise sqlite3.DatabaseError("GAS候補の受付履歴を確定できません．")
            return True

    def gas_candidate_intent(self, attempt_id):
        return self.db.execute(
            "SELECT candidate_id,candidate_digest,base_release_id,state FROM gas_candidate_intents WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()

    def attempt_history_page(
        self, *, status_class=None, book=None, ref=None, cursor=None, limit=100, search_clause=None
    ):
        clauses, params = [], []
        sql = (
            "SELECT attempts.attempt_id,attempts.request_ref,attempts.proposal_ref,attempts.book,"
            "attempts.created,attempts.action,attempts.state,attempts.selected_count,"
            "attempts.unselected_count,attempts.effect,attempts.resolution FROM attempts"
        )
        if search_clause is not None:
            # The clause may refer to the registered book title; books.book is
            # the primary key, so this join keeps at most one row per attempt.
            sql += " LEFT JOIN books ON books.book=attempts.book"
        references = ("attempts.attempt_id", "attempts.request_ref", "attempts.proposal_ref")
        if book is not None:
            clauses.append("attempts.book=?")
            params.append(book)
        if ref is not None:
            clauses.append("(" + " OR ".join(name + "=?" for name in references) + ")")
            params.extend([ref] * len(references))
        if status_class == "unresolved_or_failure":
            states = ATTEMPT_HISTORY["unresolved"] + ATTEMPT_HISTORY["failure"]
        else:
            states = ATTEMPT_HISTORY.get(status_class)
        if states:
            clauses.append("attempts.state IN (" + ",".join("?" for _ in states) + ")")
            params.extend(states)
        if search_clause is not None:
            clause, clause_params = search_clause
            clauses.append(f"({clause})")
            params.extend(clause_params)
        if cursor is not None:
            clauses.append("(attempts.created,attempts.attempt_id) < (?,?)")
            params.extend(cursor)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY attempts.created DESC,attempts.attempt_id DESC"
        limit = min(max(int(limit), 1), 200)
        return self.db.execute(sql + " LIMIT ?", [*params, limit]).fetchall()

    def find_attempt(self, reference):
        return self.db.execute(
            ATTEMPTS + " WHERE attempt_id=? OR request_ref=? ORDER BY created DESC,attempt_id DESC LIMIT 1",
            (reference, reference),
        ).fetchone()

    def reserve_owned(self, digest, owner_attempt, proposal_ref, selected_op_ids, append_key=None, *, book=None):
        """Claim digest and optional semantic append key; safe inside a caller transaction.

        A savepoint makes a conflicting append key leave no partial reservation.
        """
        if not all(isinstance(value, str) and value for value in (digest, owner_attempt, proposal_ref)):
            raise ValueError("予約参照を確認してください．")
        if append_key is not None and not re.fullmatch(r"append:v3:[0-9a-f]{64}", append_key):
            raise ValueError("追記予約キーを確認してください．")
        if isinstance(selected_op_ids, (str, bytes)):
            raise ValueError("選択操作IDを確認してください．")
        op_ids = tuple(selected_op_ids)
        if any(not isinstance(item, str) or not item for item in op_ids) or len(op_ids) != len(set(op_ids)):
            raise ValueError("選択操作IDを確認してください．")
        encoded = json.dumps(op_ids, ensure_ascii=False, separators=(",", ":"))

        def rollback():
            self.db.execute("ROLLBACK TO reserve_owned")
            self.db.execute("RELEASE reserve_owned")
            return False

        self.db.execute("SAVEPOINT reserve_owned")
        try:
            reserved, job, owner = self.db.execute(
                "SELECT EXISTS(SELECT 1 FROM reservations WHERE digest=?1),"
                "EXISTS(SELECT 1 FROM jobs WHERE digest=?1),"
                "(SELECT owner_attempt FROM reservation_owners WHERE digest=?1)",
                (digest,),
            ).fetchone()
            if (reserved or job) and owner != owner_attempt:
                return rollback()
            if not reserved:
                self.db.execute("INSERT INTO reservations VALUES(?)", (digest,))
            self.db.execute(
                "INSERT OR REPLACE INTO reservation_owners VALUES(?,?,?,?)",
                (digest, owner_attempt, proposal_ref, encoded),
            )
            if append_key is not None:
                prior = self.db.execute(
                    "SELECT r.book,a.state,a.effect FROM append_reservations r "
                    "LEFT JOIN attempts a ON a.attempt_id=r.owner_attempt AND a.book=r.book "
                    "WHERE r.semantic_key=? AND r.owner_attempt<>?",
                    (append_key, owner_attempt),
                ).fetchone()
                if prior:
                    prior_book, state, effect = prior
                    if (
                        prior_book != book
                        or state is None
                        or state in ATTEMPT_HISTORY["unresolved"]
                        or effect in ("unknown", "possibly_visible")
                    ):
                        return rollback()
                self.db.execute(
                    "INSERT OR REPLACE INTO append_reservations "
                    "(semantic_key,owner_attempt,proposal_ref,digest,selected_op_ids,book) VALUES(?,?,?,?,?,?)",
                    (append_key, owner_attempt, proposal_ref, digest, encoded, book),
                )
            self.db.execute("RELEASE reserve_owned")
            return True
        except BaseException:
            rollback()
            raise

    def release_append_reservation(self, owner_attempt):
        """Release semantic append blockers only after the caller proves no external effect."""
        with nullcontext() if self.db.in_transaction else self.db:
            return self.db.execute("DELETE FROM append_reservations WHERE owner_attempt=?", (owner_attempt,)).rowcount

    def release_owned_reservation(self, digest, owner_attempt):
        """Release one digest reservation only when the recorded attempt still owns it."""
        with nullcontext() if self.db.in_transaction else self.db:
            if not self.db.execute(
                "DELETE FROM reservation_owners WHERE digest=? AND owner_attempt=?", (digest, owner_attempt)
            ).rowcount:
                return False
            self.db.execute("DELETE FROM reservations WHERE digest=?", (digest,))
            self.db.execute(
                "DELETE FROM append_reservations WHERE owner_attempt=? AND digest=?", (owner_attempt, digest)
            )
            return True

    def headers(self, book):
        return set(self.db.execute("SELECT gid,row,first_col,last_col FROM headers WHERE book=?", (book,)))

    @staticmethod
    def allows_header(headers, gid, row, first_col, last_col):
        return any(g == gid and r == row and left <= first_col <= last_col <= right for g, r, left, right in headers)

    def append_ids(self, book):
        return {gid for (gid,) in self.db.execute("SELECT gid FROM appends WHERE book=?", (book,))}

    def log(self, book, status, operation, *, attempt_id=None):
        with self.db:
            self.db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?)",
                (attempt_id or "read-" + secrets.token_hex(16), book, int(time.time()), status, operation),
            )

    def history(self):
        return self.db.execute(
            "SELECT created,book,status,operations FROM jobs ORDER BY rowid DESC LIMIT 200"
        ).fetchall()


def runtime_database(folder):
    return folder / "history.sqlite"


ERROR_LOG_LIMIT = 256 * 1024
GOOGLE_STATUS = frozenset(
    {
        "CANCELLED",
        "UNKNOWN",
        "INVALID_ARGUMENT",
        "DEADLINE_EXCEEDED",
        "NOT_FOUND",
        "ALREADY_EXISTS",
        "PERMISSION_DENIED",
        "RESOURCE_EXHAUSTED",
        "FAILED_PRECONDITION",
        "ABORTED",
        "OUT_OF_RANGE",
        "UNIMPLEMENTED",
        "INTERNAL",
        "UNAVAILABLE",
        "DATA_LOSS",
        "UNAUTHENTICATED",
    }
)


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
            lines.append(
                f"  {name}" + (f" HTTP {status}" if type(status) is int else "") + (f" {code}" if code else "")
            )
            for frame in traceback.extract_tb(exc.__traceback__)[-12:]:
                lines.append(f"    {Path(frame.filename).name}:{frame.lineno} {frame.name}")
            exc = exc.__cause__ or exc.__context__
        folder = projects.direct(home())
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = projects.direct(folder)
        path = _private_file(folder / "errors.log")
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
    folder = projects.direct(folder)
    path = _private_file(folder / "execution.lock")
    with closing(sqlite3.connect(path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if (exc.sqlite_errorcode & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise Busy from None
            raise
        yield


def run(callback, *, store_class=Store, manage=False, report=print):
    """Run one operation; only pre-callback failures prove no submission.

    The callback settles and returns its Outcome. This wrapper turns only its
    own failures (protection, busy, history setup, an unhandled callback
    exception) into Outcomes; a callback that must survive its own reporting
    failure guards that report itself. ``manage`` keeps the dashboard's plain
    return value and integer codes.
    """

    def verdict(status, *, reason=None, stage=None):
        if manage:
            return outcome.RESULTS[status][0]
        return outcome.Outcome(status, reason=reason, stage=stage)

    issue = protection.warning()
    if issue:
        report(issue, file=sys.stderr)
        return verdict("rejected", reason="protection", stage="admission")
    callback_started = False
    try:
        folder = projects.direct(home())
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = projects.direct(folder)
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
        if not callback_started and isinstance(error, (PermissionError, IsADirectoryError)):
            reason = "history_access"

    # An exception variable bound by 'except ... as exc' is cleared afterwards.
    # Retain a separate reference above so log failure cannot alter the verdict.
    stage = "execute" if callback_started else "history"
    record_error(exc, stage=stage)
    if callback_started:
        report(
            "処理を完了できません．結果を確認できないため，再実行せず履歴と対象を照合してください．", file=sys.stderr
        )
        return 1 if manage else verdict("unknown", reason=reason, stage=stage)
    report(
        str(exc)
        if isinstance(exc, UnsupportedHistory)
        else f"処理は開始していません．{outcome.REASONS[reason]}．"
        if reason == "history_access"
        else "処理は開始していません．設定・履歴または保存先を確認してください．",
        file=sys.stderr,
    )
    return verdict("rejected", reason=reason, stage=stage)
