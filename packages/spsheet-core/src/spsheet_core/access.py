"""Shared on-demand execution, permission storage and history. No Google calls here."""
from contextlib import closing, contextmanager, nullcontext
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import time

from . import protection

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
                elif version != 3:
                    raise sqlite3.DatabaseError("unsupported history version")
        except BaseException:
            self.db.close()
            raise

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
        return row[0] if row else limit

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
            self.db.execute("INSERT OR REPLACE INTO settings VALUES('paused',?)", (int(bool(paused)),))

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
               auto_disclosure=None, title=None):
        with self.db:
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

    def headers(self, book):
        return set(self.db.execute("SELECT gid,row,first_col,last_col FROM headers WHERE book=?", (book,)))

    def allows_header(self, book, gid, row, first_col, last_col):
        return any(g == gid and r == row and left <= first_col <= last_col <= right
                   for g, r, left, right in self.headers(book))

    def append_ids(self, book):
        return {gid for gid, in self.db.execute("SELECT gid FROM appends WHERE book=?", (book,))}

    def allows_append(self, book, gid):
        return gid in self.append_ids(book)

    def log(self, book, status, operation):
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                            ("read-" + secrets.token_hex(16), book, int(time.time()), status, operation))

    def history(self):
        return self.db.execute("SELECT created,book,status,operations FROM jobs ORDER BY rowid DESC LIMIT 200").fetchall()


ERROR_LOG_LIMIT = 256 * 1024


def record_error(exc):
    """Keep where an unexpected exception came from, for the person who runs the executor.

    Only exception class names, HTTP status codes and code locations are written. Messages,
    arguments and local values can contain cell values, file names or API responses and are
    never recorded. The log lives in home(), which AI tools cannot read. Never raises.
    """
    import traceback
    from datetime import datetime, timezone

    try:
        lines = [datetime.now(timezone.utc).isoformat(timespec="seconds")]
        seen = set()
        while exc is not None and id(exc) not in seen and len(seen) < 8:
            seen.add(id(exc))
            name = f"{type(exc).__module__}.{type(exc).__qualname__}"
            status = getattr(getattr(exc, "response", None), "status_code", None)
            lines.append(f"  {name}" + (f" HTTP {status}" if type(status) is int else ""))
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
    """Check the installation before opening any user state. Never echo raw exceptions."""
    issue = protection.warning()
    if issue:
        report(issue, file=sys.stderr)
        return 1
    try:
        folder = home()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with nullcontext() if manage else exclusive(folder):
            store = store_class(folder / "history.sqlite")
            with closing(store.db):
                try:
                    return callback(store)
                except (ConnectionError, TimeoutError) as exc:
                    record_error(exc)
                    report("処理を完了できません．認証設定，共有権限，画面を表示できる環境かを確認してください．", file=sys.stderr)
                    return 1
    except Busy:
        report("別の依頼を処理中です．今回の依頼は実行していません．", file=sys.stderr)
        return 4
    except (sqlite3.Error, OSError) as exc:
        record_error(exc)
        report("設定・履歴または保存先を利用できません．再実行前に保存先と履歴を確認してください．", file=sys.stderr)
    except Exception as exc:
        record_error(exc)
        report("処理を完了できません．認証設定，共有権限，画面を表示できる環境かを確認してください．", file=sys.stderr)
    return 1
