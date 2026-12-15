import io
from contextlib import closing, redirect_stderr
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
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
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute("DROP TABLE disclosures")
            db.execute("DROP TABLE policy_rev")
            db.execute("DROP TABLE policy_global")
            db.execute("DROP TABLE attempts")
        store = self.store()
        self.assertEqual(store.disclosure("a"), "limited")
        self.assertEqual(store.auto_disclosure("a"), "limited")
        self.assertEqual(store.mode("a", "structure"), "許可")
        self.assertEqual(store.mode("a", "delete"), "禁止")
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone(), (4,))
        store.update("a", {}, disclosure="full", auto_disclosure="full")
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
                CREATE TABLE disclosure_prefs (book TEXT PRIMARY KEY, auto_level TEXT);
                CREATE TABLE headers (book TEXT, gid INTEGER, row INTEGER, first_col INTEGER, last_col INTEGER,
                                      PRIMARY KEY(book, gid, row, first_col, last_col));
                CREATE TABLE appends (book TEXT, gid INTEGER, PRIMARY KEY(book, gid));
                CREATE TABLE jobs (digest TEXT PRIMARY KEY, book TEXT, created INTEGER, status TEXT, operations TEXT);
                CREATE TABLE reservations (digest TEXT PRIMARY KEY);
                CREATE TABLE managed (book TEXT, gid INTEGER, name TEXT, PRIMARY KEY(book, gid));
                CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT);
                INSERT INTO rules VALUES('book_full','structure','許可',0),('book_lim','delete','禁止',0);
                INSERT INTO disclosures VALUES('book_full','full'),('book_lim','limited');
                INSERT INTO disclosures VALUES('fallback_full','full');
                INSERT INTO disclosure_prefs VALUES('book_full','full');
                INSERT INTO headers VALUES('book_full',0,1,1,4);
                INSERT INTO appends VALUES('book_full',0);
                INSERT INTO jobs VALUES('d1','book_full',100,'取得','構造');
                INSERT INTO reservations VALUES('r1');
                INSERT INTO managed VALUES('book_full',0,'Tab1');
                INSERT INTO settings VALUES('paused','0');
            """)
        store = self.store()
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone(), (4,))
        self.assertEqual(store.mode("book_full", "structure"), "許可")
        self.assertEqual(store.mode("book_lim", "delete"), "禁止")
        self.assertEqual(store.disclosure("book_full"), "full")
        self.assertEqual(store.auto_disclosure("book_full"), "full")
        self.assertEqual(store.auto_disclosure("fallback_full"), "limited")
        self.assertEqual(store.disclosure("book_lim"), "limited")
        self.assertEqual(store.auto_disclosure("book_lim"), "limited")
        self.assertEqual(store.headers("book_full"), {(0, 1, 1, 4)})
        self.assertEqual(store.append_ids("book_full"), {0})
        self.assertEqual(store.history(), [(100, "book_full", "取得", "構造")])
        self.assertEqual(store.db.execute("SELECT * FROM reservations").fetchall(), [("r1",)])
        self.assertEqual(store.db.execute("SELECT * FROM managed").fetchall(), [("book_full", 0, "Tab1")])
        self.assertEqual(store.db.execute("SELECT * FROM reservation_owners").fetchall(), [])
        # Lowering limit to limited records auto_disclosure=limited; raising back keeps auto safe at limited.
        store.update("book_full", {}, disclosure="limited")
        self.assertEqual(store.auto_disclosure("book_full"), "limited")
        store.update("book_full", {}, disclosure="full")
        self.assertEqual(store.disclosure("book_full"), "full")
        self.assertEqual(store.auto_disclosure("book_full"), "limited")

    def test_v3_to_v4_policy_revisions_compare_update_and_attempt_ledger(self):
        store = self.store()
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone(), (4,))
        before = store.snapshot_policy("synthetic-book", now=10)
        self.assertEqual((before.book_rev, before.global_rev, before.auto), (0, 0, "limited"))
        saved = store.compare_update(
            "synthetic-book", before, {"rules"}, {"structure": ("許可", 0)}
        )
        self.assertIsInstance(saved, access.PolicyUpdated)
        self.assertEqual(saved.snapshot.book_rev, 1)
        conflict = store.compare_update("synthetic-book", before, {"rules"}, {"delete": ("禁止", 0)})
        self.assertIsInstance(conflict, access.PolicyConflict)
        self.assertEqual(store.mode("synthetic-book", "delete"), "確認")
        refreshed = store.snapshot_policy("synthetic-book")
        store.set_paused(True)
        conflict = store.compare_update("synthetic-book", refreshed, {"rules"}, {"delete": ("禁止", 0)})
        self.assertIsInstance(conflict, access.PolicyConflict)
        self.assertEqual(conflict.current.global_rev, refreshed.global_rev + 1)

        store.update("expired-book", {"structure": ("許可", int(time.time()) - 1)})
        expired = store.snapshot_policy("expired-book")
        result = store.compare_update("expired-book", expired, {"rules"},
                                      {"structure": ("許可", int(time.time()) - 1)})
        self.assertIsInstance(result, access.PolicyExpired)
        self.assertEqual(store.mode("expired-book", "structure"), "確認")

        attempt = store.create_attempt("synthetic-book", "write", request_ref="R-" + "1" * 32,
                                       proposal_ref="a" * 64, selected_count=2,
                                       unselected_count=1)
        self.assertTrue(store.transition_attempt(attempt, "PREPARED", "REVIEW"))
        self.assertTrue(store.start_attempt_dispatch(attempt))
        self.assertFalse(store.transition_attempt(attempt, "REVIEW", "APPLIED"))
        row = store.attempt(attempt)
        self.assertEqual(row[:3], (attempt, "R-" + "1" * 32, "a" * 64))
        self.assertEqual(row[6:9], ("DISPATCHING", 2, 1))
        self.assertEqual(store.unresolved_attempts()[0], row)
        self.assertTrue(store.transition_attempt(attempt, "DISPATCHING", "APPLIED", effect="applied"))
        self.assertEqual(store.unresolved_attempts(), [])
        second = store.create_attempt("synthetic-book", "read", request_ref="R-" + "2" * 32, state="UNKNOWN")
        self.assertEqual(store.find_attempt("R-" + "2" * 32)[0], second)
        self.assertEqual(store.attempt_history_page(status_class="unresolved", ref="R-" + "2" * 32)[0][0], second)
        store.log("synthetic-book", "結果未確認", "構造")
        self.assertEqual(len(store.history_page(status_class="unresolved", book="synthetic-book")), 1)
        page = store.history_page(limit=1)
        self.assertEqual(len(page), 1)
        self.assertEqual(store.history_page(cursor=(page[-1][0], page[-1][4])), [])

    def test_owned_digest_and_semantic_append_reservations_are_atomic(self):
        store = self.store()
        key = "append:v1:" + "a" * 64
        self.assertTrue(store.reserve_owned("digest-1", "att-one", "proposal-1", ["op-1"], key))
        self.assertEqual(store.db.execute("SELECT * FROM reservations WHERE digest='digest-1'").fetchall(),
                         [("digest-1",)])
        self.assertEqual(store.db.execute("SELECT owner_attempt,proposal_ref,selected_op_ids "
                                          "FROM reservation_owners WHERE digest='digest-1'").fetchone(),
                         ("att-one", "proposal-1", '["op-1"]'))
        self.assertFalse(store.reserve_owned("digest-2", "att-two", "proposal-2", ["op-2"], key))
        self.assertIsNone(store.db.execute("SELECT 1 FROM reservations WHERE digest='digest-2'").fetchone())
        self.assertTrue(store.reserve_owned("digest-1", "att-one", "proposal-1", ["op-2"], key))
        self.assertEqual(store.db.execute("SELECT selected_op_ids FROM reservation_owners "
                                          "WHERE digest='digest-1'").fetchone(), ('["op-2"]',))

        # Pre-v4 digest rows have no owner metadata and cannot be adopted.
        store.db.execute("INSERT INTO reservations VALUES('legacy-opaque')")
        self.assertFalse(store.reserve_owned("legacy-opaque", "att-one", "proposal-1", ["op-1"]))
        self.assertEqual(store.release_append_reservation("att-one"), 1)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM reservations WHERE digest='digest-1'").fetchone(), (1,))
        with self.assertRaises(ValueError):
            store.reserve_owned("digest-3", "att-three", "proposal-3", ["duplicate", "duplicate"])

    def test_v3_migration_rolls_back_new_schema_if_attempt_migration_fails(self):
        store = self.store()
        store.db.close()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=3")
            db.execute("DROP TABLE policy_rev")
            db.execute("DROP TABLE policy_global")
            db.execute("DROP TABLE attempts")
            db.execute("CREATE TABLE attempts (synthetic TEXT)")
        with self.assertRaises(sqlite3.DatabaseError):
            access.Store(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (3,))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='policy_global'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='policy_rev'").fetchone())

    def test_open_legacy_connection_is_rejected_after_in_place_v4_migration(self):
        store = self.store()
        store.update("legacy-book", {"structure": ("確認", 0)})
        store.db.close()
        with closing(sqlite3.connect(self.path)) as db:
            for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                db.execute(f'DROP TRIGGER "{name}"')
            for table in ("policy_rev", "policy_global", "attempts"):
                db.execute(f"DROP TABLE {table}")
            db.execute("DELETE FROM settings WHERE name='v4_write_guard'")
            db.execute("PRAGMA user_version=3")
            db.commit()
        old_connection = sqlite3.connect(self.path)
        self.addCleanup(old_connection.close)
        self.assertEqual(old_connection.execute("SELECT mode FROM rules WHERE book='legacy-book'").fetchone(), ("確認",))
        migrated = access.Store(access.runtime_database(self.folder))
        self.addCleanup(migrated.db.close)
        self.assertEqual(migrated.db.execute("PRAGMA user_version").fetchone(), (4,))
        self.assertIsNotNone(migrated.db.execute("SELECT 1 FROM sqlite_master WHERE name='policy_rev'").fetchone())
        with self.assertRaises(sqlite3.IntegrityError):
            migrated.db.execute("UPDATE rules SET mode='禁止' WHERE book='legacy-book' AND action='structure'")
        migrated.db.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            old_connection.execute("UPDATE rules SET mode='許可' WHERE book='legacy-book' AND action='structure'")
        old_connection.rollback()
        self.assertEqual(migrated.mode("legacy-book", "structure"), "確認")
        migrated.update("legacy-book", {"structure": ("許可", 0)})
        self.assertEqual(migrated.mode("legacy-book", "structure"), "許可")
