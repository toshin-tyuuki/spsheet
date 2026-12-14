import io
from contextlib import closing, redirect_stderr
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from spsheet_core import access


class AccessTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        self.home = self.enterContext(patch.object(access, "home", return_value=self.folder))
        self.warning = self.enterContext(patch.object(access.protection, "warning", return_value=None))

    def store(self):
        store = access.Store(self.path)
        self.addCleanup(store.db.close)
        return store

    def test_migration_keeps_prohibitions_jobs_and_reservations(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE rules (book TEXT, action TEXT, mode TEXT, expires INTEGER, PRIMARY KEY(book, action));
                INSERT INTO rules VALUES('a','delete','禁止',0),('a','structure','許可',0);
                CREATE TABLE jobs (digest TEXT PRIMARY KEY, book TEXT, created INTEGER, status TEXT, operations TEXT);
                INSERT INTO jobs VALUES('d','a',1,'結果未確認','追記');
                CREATE TABLE reservations (digest TEXT PRIMARY KEY);
                INSERT INTO reservations VALUES('partial');
                CREATE TABLE managed (book TEXT,gid INTEGER,name TEXT,PRIMARY KEY(book,gid));
                INSERT INTO managed VALUES('a',0,'Tab');
            """)
        store = self.store()
        self.assertEqual(store.mode("a", "structure"), "確認")
        self.assertEqual(store.mode("a", "delete"), "禁止")
        self.assertEqual(store.history(), [(1, "a", "結果未確認", "追記")])
        self.assertEqual(store.db.execute("SELECT * FROM reservations").fetchall(), [("partial",)])
        self.assertEqual(store.db.execute("SELECT * FROM managed").fetchall(), [("a", 0, "Tab")])
        store.update("a", {"structure": ("許可", 0)})
        self.assertEqual(self.store().mode("a", "structure"), "許可")

    def test_unexpected_errors_are_logged_without_their_content(self):
        def fail(_store):
            try:
                raise KeyError("cell-canary")
            except KeyError as exc:
                raise RuntimeError("path-canary C:/secret/projects") from exc

        output = io.StringIO()
        self.assertEqual(access.run(fail, report=lambda message, **_: output.write(message)), 1)
        log = (self.folder / "errors.log").read_text(encoding="utf-8")
        self.assertIn("builtins.RuntimeError", log)
        self.assertIn("builtins.KeyError", log)
        self.assertIn("test_access.py", log)
        for text in ("canary", "secret", "projects"):
            self.assertNotIn(text, log + output.getvalue())
        self.assertNotIn("errors.log", output.getvalue())
        # Bounded: an oversized log is rotated instead of growing forever.
        (self.folder / "errors.log").write_bytes(b"x" * (access.ERROR_LOG_LIMIT + 1))
        access.record_error(ValueError("again"))
        self.assertTrue((self.folder / "errors.log.1").exists())
        self.assertLess((self.folder / "errors.log").stat().st_size, 1000)

    def test_failed_migration_rolls_back_schema_and_data(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE rules (book TEXT, action TEXT, mode TEXT, expires INTEGER);
                INSERT INTO rules VALUES('a','structure','許可',0);
                CREATE TRIGGER fail BEFORE UPDATE ON rules BEGIN SELECT RAISE(ABORT,'synthetic'); END;
            """)
            callback = Mock()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(access.run(callback), 1)
            callback.assert_not_called()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT mode FROM rules").fetchone(), ("許可",))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone())

    def test_disclosure_migration_defaults_to_limited_and_keeps_existing_access(self):
        store = self.store()
        store.update("a", {"structure": ("許可", 0), "delete": ("禁止", 0)})
        store.db.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=1")
            db.execute("DROP TABLE disclosures")
        store = self.store()
        self.assertEqual(store.disclosure("a"), "limited")
        self.assertEqual(store.auto_disclosure("a"), "limited")
        self.assertEqual(store.mode("a", "structure"), "許可")
        self.assertEqual(store.mode("a", "delete"), "禁止")
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone(), (3,))
        store.update("a", {}, disclosure="full")
        self.assertEqual(store.disclosure("a"), "full")
        self.assertEqual(store.auto_disclosure("a"), "full")
        # Auto default can stay limited while management limit remains full.
        store.update("a", {}, auto_disclosure="limited")
        self.assertEqual(store.disclosure("a"), "full")
        self.assertEqual(store.auto_disclosure("a"), "limited")
        # Lowering management limit to limited also clamps auto default to limited.
        store.update("a", {}, disclosure="limited")
        self.assertEqual(store.disclosure("a"), "limited")
        self.assertEqual(store.auto_disclosure("a"), "limited")
        # Book title cache survives reopen.
        store.set_book_title("a", "合成の売上台帳")
        self.assertEqual(self.store().book_title("a"), "合成の売上台帳")
        with self.assertRaises(ValueError):
            store.update("a", {}, disclosure="unmasked")

    def test_scope_and_pause(self):
        store = self.store()
        store.update("a", {"header": ("許可", 0), "cells": ("禁止", 0)},
                     headers=[(0, 1, 2, 5)], append_ids=[0, 2])
        self.assertTrue(store.allows_header("a", 0, 1, 2, 4))
        for bad in [("a", 0, 1, 1, 4), ("b", 0, 1, 2, 4), ("a", 0, 2, 2, 4), ("a", 1, 1, 2, 4)]:
            self.assertFalse(store.allows_header(*bad))
        self.assertTrue(store.allows_append("a", 0))
        self.assertFalse(store.allows_append("a", 1))
        with self.assertRaises(ValueError):
            store.update("a", {"header": ("禁止", 0)}, headers=[(0, 1, 0, 2)])
        self.assertEqual(store.mode("a", "header"), "許可")
        self.assertEqual(store.headers("a"), {(0, 1, 2, 5)})
        manager = self.store()
        manager.set_paused(True)
        self.assertEqual(store.mode("a", "header"), "確認")
        self.assertEqual(store.mode("a", "cells"), "禁止")
        manager.set_paused(False)
        self.assertEqual(store.mode("a", "header"), "許可")
        for action in ("cells", "edit", "delete"):
            with self.assertRaises(ValueError):
                store.update("a", {action: ("許可", 0)})

    def test_process_lock_is_released_on_crash_and_does_not_block_management(self):
        code = """from spsheet_core.access import exclusive
from pathlib import Path
import sys
with exclusive(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-I", "-c", code, str(self.folder)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                operation = Mock(return_value=0)
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(access.run(operation), 4)
                operation.assert_not_called()
                self.assertEqual(access.run(lambda store: int(store.paused()), manage=True), 0)
            finally:
                child.kill()
                child.wait(timeout=10)
        self.assertEqual(access.run(operation), 0)
        operation.assert_called_once()

    def test_no_state_before_protection_and_no_raw_exception(self):
        callback = Mock(side_effect=RuntimeError("synthetic-private-data"))
        with redirect_stderr(io.StringIO()) as err:
            self.warning.return_value = "開発用の環境です．"
            self.assertEqual(access.run(callback), 1)
            self.home.assert_not_called()
            callback.assert_not_called()
            self.warning.return_value = None
            self.assertEqual(access.run(callback), 1)
        self.assertNotIn("synthetic-private-data", err.getvalue())

    def test_v2_to_v3_migration_preserves_disclosures_scopes_and_auto_fallback(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                PRAGMA user_version = 2;
                CREATE TABLE rules (book TEXT, action TEXT, mode TEXT, expires INTEGER, PRIMARY KEY(book, action));
                CREATE TABLE disclosures (book TEXT PRIMARY KEY, level TEXT);
                CREATE TABLE headers (book TEXT, gid INTEGER, row INTEGER, first_col INTEGER, last_col INTEGER,
                                      PRIMARY KEY(book, gid, row, first_col, last_col));
                CREATE TABLE appends (book TEXT, gid INTEGER, PRIMARY KEY(book, gid));
                CREATE TABLE jobs (digest TEXT PRIMARY KEY, book TEXT, created INTEGER, status TEXT, operations TEXT);
                CREATE TABLE reservations (digest TEXT PRIMARY KEY);
                CREATE TABLE managed (book TEXT, gid INTEGER, name TEXT, PRIMARY KEY(book, gid));
                CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT);
                INSERT INTO rules VALUES('book_full','structure','許可',0),('book_lim','delete','禁止',0);
                INSERT INTO disclosures VALUES('book_full','full'),('book_lim','limited');
                INSERT INTO headers VALUES('book_full',0,1,1,4);
                INSERT INTO appends VALUES('book_full',0);
                INSERT INTO jobs VALUES('d1','book_full',100,'取得','構造');
                INSERT INTO reservations VALUES('r1');
                INSERT INTO managed VALUES('book_full',0,'Tab1');
                INSERT INTO settings VALUES('paused','0');
            """)
        store = self.store()
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone(), (3,))
        self.assertEqual(store.mode("book_full", "structure"), "許可")
        self.assertEqual(store.mode("book_lim", "delete"), "禁止")
        self.assertEqual(store.disclosure("book_full"), "full")
        self.assertEqual(store.auto_disclosure("book_full"), "full")
        self.assertEqual(store.disclosure("book_lim"), "limited")
        self.assertEqual(store.auto_disclosure("book_lim"), "limited")
        self.assertEqual(store.headers("book_full"), {(0, 1, 1, 4)})
        self.assertEqual(store.append_ids("book_full"), {0})
        self.assertEqual(store.history(), [(100, "book_full", "取得", "構造")])
        self.assertEqual(store.db.execute("SELECT * FROM reservations").fetchall(), [("r1",)])
        self.assertEqual(store.db.execute("SELECT * FROM managed").fetchall(), [("book_full", 0, "Tab1")])
        # Lowering limit to limited records auto_disclosure=limited; raising back keeps auto safe at limited.
        store.update("book_full", {}, disclosure="limited")
        self.assertEqual(store.auto_disclosure("book_full"), "limited")
        store.update("book_full", {}, disclosure="full")
        self.assertEqual(store.disclosure("book_full"), "full")
        self.assertEqual(store.auto_disclosure("book_full"), "limited")
