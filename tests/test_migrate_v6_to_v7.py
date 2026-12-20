from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from scripts import migrate_v6_to_v7 as migration
from spsheet_core import access
from spsheet_write.engine import Store


class MigrationV6ToV7Test(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        store = Store(self.path)
        with closing(store.db) as db:
            self.attempt = store.create_attempt("book", "write", state="APPLIED")
            store.reserve_owned("digest", self.attempt, "proposal", ["op-1"], book="book")
            db.executescript("""
                PRAGMA user_version=6;
                INSERT INTO rules VALUES('book','structure','許可',0);
                INSERT INTO rules VALUES('book','delete','禁止',0);
                INSERT INTO jobs VALUES('digest','book',123,'applied','synthetic');
                INSERT INTO write_vetoes VALUES('book','veto-digest',123);
                INSERT INTO write_veto_members VALUES('book','veto-digest','member-1');
            """)

    def test_one_shot_backup_and_preserves_safety_records(self):
        saved = migration.migrate(self.folder)
        with closing(sqlite3.connect(saved)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone(), (6,))
            self.assertEqual(old.execute("SELECT mode FROM rules WHERE action='delete'").fetchone(), ("禁止",))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (7,))
            self.assertEqual(db.execute("SELECT mode FROM rules WHERE action='structure'").fetchone(), ("許可",))
            self.assertEqual(db.execute("SELECT state FROM attempts WHERE attempt_id=?", (self.attempt,)).fetchone(),
                             ("APPLIED",))
            self.assertEqual(db.execute("SELECT digest FROM reservations").fetchall(), [("digest",)])
            self.assertEqual(db.execute("SELECT owner_attempt FROM reservation_owners").fetchall(),
                             [(self.attempt,)])
            self.assertEqual(db.execute("SELECT * FROM write_vetoes").fetchall(),
                             [("book", "veto-digest", 123)])
            self.assertEqual(db.execute("SELECT * FROM write_veto_members").fetchall(),
                             [("book", "veto-digest", "member-1")])
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)

    def test_v6_without_auxiliary_tables_migrates_and_reopens(self):
        auxiliary = ("write_vetoes", "write_veto_labels", "write_veto_members", "retry_attempts")
        with closing(sqlite3.connect(self.path)) as db:
            for name in auxiliary:
                db.execute(f"DROP TABLE {name}")
        saved = migration.migrate(self.folder)
        with closing(sqlite3.connect(saved)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone(), (6,))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (7,))
            tables = {name for name, in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertTrue(set(auxiliary).isdisjoint(tables))  # Migration itself adds nothing.
        store = access.Store(self.path)
        with closing(store.db) as db:
            self.assertEqual(db.execute("SELECT mode FROM rules WHERE action='delete'").fetchone(), ("禁止",))
            self.assertEqual(store.list_vetoes("book"), [])
            self.assertEqual(db.execute("SELECT count(*) FROM retry_attempts").fetchone(), (0,))

    def test_unsupported_version_is_untouched(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=5")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)

    def test_preserves_extra_table_with_a_quoted_identifier(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('CREATE TABLE "extra""history" (text); INSERT INTO "extra""history" VALUES (1);')
        backup = migration.migrate(self.folder)
        for path in (backup, self.path):
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT text FROM "extra""history"').fetchall(), [(1,)])

    def test_refuses_to_update_through_a_hard_link(self):
        alias = self.folder / "alias.sqlite"
        os.link(self.path, alias)
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        with closing(sqlite3.connect(alias)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (6,))

    def test_failed_version_change_rolls_back(self):
        with patch.object(migration, "validate_v7", side_effect=sqlite3.DatabaseError("synthetic")):
            with self.assertRaises(sqlite3.DatabaseError):
                migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (6,))
            self.assertEqual(db.execute("SELECT mode FROM rules WHERE action='delete'").fetchone(), ("禁止",))


if __name__ == "__main__":
    unittest.main()
