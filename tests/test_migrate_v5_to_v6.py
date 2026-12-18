from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import migrate_v5_to_v6 as migration
from scripts import migrate_v6_to_v7 as migration_v7
from spsheet_core import access
from spsheet_write.engine import Store


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        # v0.5.1 shares the current column definitions, but guards policy writes.
        store = Store(self.path)
        with closing(store.db) as db:
            self.attempt = store.create_attempt("book", "write", state="DISPATCHING")
            store.reserve_owned("digest", self.attempt, "ref", ["1"],
                                "append:v2:" + "a" * 64, book="book")
            db.executescript("""
                PRAGMA user_version=5;
                CREATE TABLE legacy_job_aliases(legacy_digest TEXT PRIMARY KEY);
                INSERT INTO settings VALUES('v4_write_guard',0);
                INSERT INTO rules VALUES('book','edit','禁止',0);
                INSERT INTO retry_attempts VALUES('retry','digest',7);
                UPDATE policy_global SET rev=9;
                CREATE TRIGGER guard_v4_rules_update BEFORE UPDATE ON rules
                    BEGIN SELECT RAISE(ABORT,'policy update requires schema v4'); END;
            """)

    def test_backup_and_write_guards(self):
        saved = migration.migrate(self.folder)
        with closing(sqlite3.connect(saved)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone(), (5,))
            with self.assertRaises(sqlite3.IntegrityError):
                old.execute("UPDATE rules SET mode='確認'")
        self.assertEqual(migration_v7.migrate(self.folder).name, "history.sqlite")
        store = Store(self.path)
        with closing(store.db) as db:
            self.assertEqual(store.mode("book", "edit"), "禁止")
            self.assertEqual(store.attempt(self.attempt)[6], "DISPATCHING")
            self.assertFalse(store.reserve_owned("digest", "other", "ref", ["1"]))
            self.assertEqual(db.execute("SELECT rev FROM policy_global").fetchone(), (9,))
            self.assertEqual(db.execute("SELECT * FROM retry_attempts").fetchall(), [("retry", "digest", 7)])
            self.assertNotIn("legacy_job_aliases", migration.tables(db))
            db.execute("UPDATE rules SET mode='確認'")
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)

    def test_read_only_installation_and_wal(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("DROP TABLE retry_attempts")
            saved = migration.migrate(self.folder)
        with closing(sqlite3.connect(saved)) as old:
            self.assertNotIn("retry_attempts", migration.tables(old))
        with closing(sqlite3.connect(self.path)) as new:
            self.assertEqual(new.execute("PRAGMA user_version").fetchone(), (6,))
            self.assertIn("retry_attempts", migration.tables(new))

    def test_busy_or_unsupported_history_is_untouched(self):
        with access.exclusive(self.folder), self.assertRaises(access.Busy):
            migration.migrate(self.folder)
        original = self.path.read_bytes()
        for sql in ("PRAGMA user_version=4", "PRAGMA user_version=7", "DROP TABLE rules",
                    "INSERT INTO legacy_job_aliases VALUES('old')",
                    "INSERT INTO reservations VALUES('unknown')",
                    "UPDATE append_reservations SET semantic_key='append:v1:old'"):
            with self.subTest(sql=sql):
                self.path.write_bytes(original)
                with closing(sqlite3.connect(self.path)) as db:
                    db.executescript(sql)
                before = self.path.read_bytes()
                with self.assertRaises(ValueError):
                    migration.migrate(self.folder)
                self.assertEqual(self.path.read_bytes(), before)

    def test_failure_after_copy_rolls_back(self):
        with patch.object(migration, "check", side_effect=[None, None, sqlite3.DatabaseError]):
            with self.assertRaises(sqlite3.DatabaseError):
                migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertIn("legacy_job_aliases", migration.tables(db))
            self.assertEqual(db.execute("SELECT mode FROM rules").fetchone(), ("禁止",))
