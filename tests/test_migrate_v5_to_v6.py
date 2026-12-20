from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import migrate_v5_to_v6 as migration
from scripts import migrate_v6_to_v7 as migration_v7
from spsheet_core import access
from spsheet_write.changes import ChangePlan
from spsheet_write.engine import Store

ROOT = Path(__file__).resolve().parents[1]
BOOK = "1syntheticBookForV051MigrationTest00001"
V051_REF = "v0.5.1"

_V051_BUILDER = r"""
import json
from pathlib import Path
import sqlite3
import sys

core_src, read_src, write_src, writer_path, readonly_path, book = sys.argv[1:7]
root = Path(core_src).parents[2].resolve()
sys.path[:0] = [core_src, read_src, write_src]

from spsheet_core import access as old_access
assert Path(old_access.__file__).resolve().is_relative_to(root), old_access.__file__

# 1. Read-only installation (access.Store only: no retry_attempts, no write_vetoes*).
ro = old_access.Store(readonly_path)
try:
    ro.update(book, {"structure": ("許可", 0), "edit": ("禁止", 0)},
              disclosure="full", auto_disclosure="limited", title="閲覧専用")
    ro_attempt = ro.create_attempt(book, "read", state="PUBLISHED")
    ro.log(book, "取得", "structure", attempt_id=ro_attempt)
    ro.db.execute("PRAGMA journal_mode=WAL")
    # Leave a committed row in the WAL before closing.
    ro.set_paused(True)
    ro_meta = {
        "attempt": ro_attempt,
        "book_rev": ro.policy_revision(book),
        "global_rev": ro.global_revision(),
    }
finally:
    ro.db.close()

# 2. Writer installation (engine.Store: includes retry_attempts, no write_vetoes*).
from spsheet_write.changes import ChangePlan as OldChangePlan
from spsheet_write import engine as old_engine
assert Path(old_engine.__file__).resolve().is_relative_to(root), old_engine.__file__

store = old_engine.Store(writer_path)
try:
    store.update(
        book,
        {"edit": ("禁止", 0), "structure": ("許可", 0), "append": ("許可", 0), "delete": ("確認", 0)},
        headers={(10, 1, 1, 4)},
        append_ids={10},
        disclosure="full",
        auto_disclosure="limited",
        title="予算管理",
    )
    store.set_paused(True)

    # Applied write attempt + reservation + job + retry_attempts + managed tab.
    write_plan = OldChangePlan(book, "入力更新", {"明細": 10}, [
        {"op": "write", "sheet": "明細", "range": "A2:B2", "values": [["A", 1]]},
    ])
    write_digest = store.claim(write_plan)
    assert write_digest is not None
    write_attempt = store.attempt_for(write_digest)
    assert store.transition_attempt(write_attempt, "PREPARED", "REVIEW")
    assert store.transition_attempt(write_attempt, "REVIEW", "READY")
    assert store.transition_attempt(write_attempt, "READY", "DISPATCHING")
    assert store.transition_attempt(write_attempt, "DISPATCHING", "APPLIED", effect="applied")
    store.record(write_digest, "確認して適用")
    with store.db:
        store.db.execute("INSERT INTO managed VALUES(?,?,?)", (book, 20, "集計"))
        store.db.execute("INSERT INTO retry_attempts VALUES(?,?,?)", ("retry-digest", write_digest, 1000))

    # Unresolved append attempt with append:v2:* semantic key, reason and stage.
    append_plan = OldChangePlan(book, "末尾追記", {"明細": 10}, [
        {"op": "append", "sheet": "明細", "values": [["row1", 100]]},
    ])
    append_digest = old_engine.fingerprint(append_plan)
    append_key = old_engine.append_semantic_key(append_plan)
    assert append_key and append_key.startswith("append:v2:")
    append_attempt = store.create_attempt(
        book, "write", proposal_ref=append_digest, state="DISPATCHING", selected_count=1
    )
    assert store.reserve_owned(
        append_digest, append_attempt, append_digest, ["1"], append_key=append_key, book=book
    )
    with store.db:
        store.db.execute("INSERT INTO append_attempts VALUES(?,?,?,?)",
                         (append_attempt, book, append_key, 1001))
        store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                         (append_digest, book, 1001, "送信中・結果未確認", "append"))
    store.set_attempt_reason(append_attempt, "connection", "dispatch")

    # Applied append + explicit new_append_authorizations with append:v2:*.
    reentry_plan = OldChangePlan(book, "再追記", {"明細": 10}, [
        {"op": "append", "sheet": "明細", "values": [["row2", 200]]},
    ])
    reentry_key = old_engine.append_semantic_key(reentry_plan)
    assert reentry_key and reentry_key.startswith("append:v2:")
    prior_append = store.create_attempt(book, "write", state="APPLIED", selected_count=1)
    consumed_append = store.create_attempt(book, "write", state="APPLIED", selected_count=1)
    with store.db:
        store.db.execute("UPDATE attempts SET effect='applied' WHERE attempt_id IN (?,?)",
                         (prior_append, consumed_append))
        store.db.execute("INSERT INTO append_attempts VALUES(?,?,?,?)",
                         (prior_append, book, reentry_key, 1002))
        store.db.execute("INSERT INTO append_attempts VALUES(?,?,?,?)",
                         (consumed_append, book, reentry_key, 1003))
        store.db.execute("INSERT INTO new_append_authorizations VALUES(?,?,?,?,?)",
                         (prior_append, consumed_append, book, reentry_key, 1003))

    # Read publication intent + read job log.
    pub_attempt = store.create_attempt(book, "read", state="PUBLISHED")
    with store.db:
        store.db.execute(
            "INSERT INTO publication_intents VALUES(?,?,?,?,?,?,?,?)",
            (pub_attempt, "proj-1", "案件A", "cells", "shared/cells-1.json", "b" * 64, "basis", "PUBLISHED"),
        )
    store.log(book, "取得", "cells", attempt_id=pub_attempt)

    # GAS candidate intent with its owned job record.
    gas_digest = "c" * 64
    gas_attempt = store.create_attempt(book, "gas", proposal_ref=gas_digest, state="READY")
    assert store.reserve_owned(gas_digest, gas_attempt, gas_digest, ["1"], book=book)
    with store.db:
        store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)",
                         (gas_digest, book, 1004, "確認中", "gas"))
    store.create_gas_candidate_intent(
        gas_attempt, gas_digest, "1" * 32, "2" * 64, "rel-1", 1, 0
    )

    meta = {
        "readonly": ro_meta,
        "write_digest": write_digest,
        "write_attempt": write_attempt,
        "append_digest": append_digest,
        "append_key": append_key,
        "append_attempt": append_attempt,
        "reentry_key": reentry_key,
        "prior_append": prior_append,
        "consumed_append": consumed_append,
        "pub_attempt": pub_attempt,
        "gas_attempt": gas_attempt,
        "book_rev": store.policy_revision(book),
        "global_rev": store.global_revision(),
    }
finally:
    store.db.close()

print(json.dumps(meta))
"""


class MigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._fixture_dir = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._fixture_dir.cleanup)
        base = Path(cls._fixture_dir.name)
        src_dir = base / "v051-src"
        tar_bytes = subprocess.check_output(
            ["git", "-C", str(ROOT), "archive", V051_REF,
             "packages/spsheet-core/src", "packages/spsheet-read/src", "packages/spsheet-write/src"]
        )
        with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as archive:
            archive.extractall(src_dir, filter="data")
        cls.writer_template = base / "writer-v051.sqlite"
        cls.readonly_template = base / "readonly-v051.sqlite"
        output = subprocess.check_output(
            [
                sys.executable, "-P", "-c", _V051_BUILDER,
                str(src_dir / "packages/spsheet-core/src"),
                str(src_dir / "packages/spsheet-read/src"),
                str(src_dir / "packages/spsheet-write/src"),
                str(cls.writer_template),
                str(cls.readonly_template),
                BOOK,
            ],
            text=True,
        )
        cls.meta = json.loads(output)
        cls.writer_bytes = cls.writer_template.read_bytes()

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        self.path.write_bytes(self.writer_bytes)

    def _copy_sqlite(self, source_path, dest_path):
        with closing(sqlite3.connect(source_path)) as src, closing(sqlite3.connect(dest_path)) as dst:
            src.backup(dst)

    def _write_plan(self):
        return ChangePlan(BOOK, "入力更新", {"明細": 10}, [
            {"op": "write", "sheet": "明細", "range": "A2:B2", "values": [["A", 1]]},
        ])

    def _append_plan(self):
        return ChangePlan(BOOK, "末尾追記", {"明細": 10}, [
            {"op": "append", "sheet": "明細", "values": [["row1", 100]]},
        ])

    def test_v5_to_v6_to_v7_preserves_policy_history_dedup_and_backups(self):
        # Verify the fixture is a genuine v0.5.1 DB without v7 veto tables.
        with closing(sqlite3.connect(self.path)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone(), (5,))
            old_tables = migration.tables(old)
            self.assertIn("legacy_job_aliases", old_tables)
            self.assertIn("retry_attempts", old_tables)
            self.assertNotIn("write_vetoes", old_tables)
            self.assertNotIn("write_veto_members", old_tables)
            triggers = [name for name, in old.execute(
                "SELECT name FROM sqlite_schema WHERE type='trigger'")]
            self.assertTrue(triggers and all(name.startswith("guard_v4_") for name in triggers))
            self.assertEqual(
                old.execute("SELECT value FROM settings WHERE name='v4_write_guard'").fetchone(),
                (0,),
            )
            with self.assertRaises(sqlite3.IntegrityError):
                old.execute("UPDATE rules SET mode='確認'")

        # Current v0.7.0 Store and v6->v7 script must refuse v5 without modifying it.
        before_v5 = self.path.read_bytes()
        with self.assertRaises(access.UnsupportedHistory):
            Store(self.path)
        with self.assertRaises(ValueError):
            migration_v7.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before_v5)

        # Stage 1: v5 -> v6.
        saved_v5 = migration.migrate(self.folder)
        self.assertEqual(saved_v5.name, "history.sqlite")
        self.assertTrue(saved_v5.parent.name.startswith("backup-v5-"))
        with closing(sqlite3.connect(saved_v5)) as backup_v5:
            self.assertEqual(backup_v5.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertNotIn("write_vetoes", migration.tables(backup_v5))
            self.assertNotIn("write_veto_members", migration.tables(backup_v5))
            self.assertIn("legacy_job_aliases", migration.tables(backup_v5))
            with self.assertRaises(sqlite3.IntegrityError):
                backup_v5.execute("UPDATE rules SET mode='確認'")

        # Intermediate v6 DB: guards/legacy dropped, still rejected by v7 Store, v5->v6 rerun rejected.
        with closing(sqlite3.connect(self.path)) as v6:
            self.assertEqual(v6.execute("PRAGMA user_version").fetchone(), (6,))
            v6_tables = migration.tables(v6)
            self.assertNotIn("legacy_job_aliases", v6_tables)
            self.assertEqual(
                v6.execute("SELECT name FROM sqlite_schema WHERE type='trigger'").fetchall(), []
            )
            self.assertIsNone(
                v6.execute("SELECT value FROM settings WHERE name='v4_write_guard'").fetchone()
            )
        before_v6 = self.path.read_bytes()
        with self.assertRaises(access.UnsupportedHistory):
            Store(self.path)
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before_v6)

        # Stage 2: v6 -> v7.
        saved_v6 = migration_v7.migrate(self.folder)
        self.assertEqual(saved_v6.name, "history.sqlite")
        self.assertTrue(saved_v6.parent.name.startswith("backup-v6-"))
        with closing(sqlite3.connect(saved_v6)) as backup_v6:
            self.assertEqual(backup_v6.execute("PRAGMA user_version").fetchone(), (6,))

        # Re-running either migration script on v7 must fail without modifying the DB.
        before_v7 = self.path.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        with self.assertRaises(ValueError):
            migration_v7.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before_v7)

        # Open migrated v7 DB with current v0.7.0 Store and verify all state.
        store = Store(self.path)
        with closing(store.db) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (7,))

            # Policy and permissions preserved, and policy writes work without v4 guards.
            self.assertTrue(store.paused())
            self.assertEqual(store.rules(BOOK)["edit"], ("禁止", 0))
            self.assertEqual(store.rules(BOOK)["structure"], ("許可", 0))
            self.assertEqual(store.rules(BOOK)["append"], ("許可", 0))
            self.assertEqual(store.rules(BOOK)["delete"], ("確認", 0))
            self.assertEqual(store.mode(BOOK, "edit"), "禁止")
            self.assertEqual(store.mode(BOOK, "structure"), "確認")  # paused overrides grants
            self.assertEqual(store.headers(BOOK), {(10, 1, 1, 4)})
            self.assertTrue(store.allows_header(store.headers(BOOK), 10, 1, 1, 4))
            self.assertEqual(store.append_ids(BOOK), {10})
            self.assertEqual(store.disclosure(BOOK), "full")
            self.assertEqual(store.auto_disclosure(BOOK), "limited")
            self.assertEqual(store.book_title(BOOK), "予算管理")
            self.assertEqual(store.policy_revision(BOOK), self.meta["book_rev"])
            self.assertEqual(store.global_revision(), self.meta["global_rev"])
            store.set_paused(False)
            self.assertFalse(store.paused())
            self.assertEqual(store.mode(BOOK, "structure"), "許可")
            self.assertEqual(store.mode(BOOK, "append"), "許可")
            store.update(BOOK, {"edit": ("確認", 0)})
            self.assertEqual(store.mode(BOOK, "edit"), "確認")

            # History, reasons/stages, intents, managed tabs and retries preserved.
            self.assertEqual(store.attempt(self.meta["write_attempt"])[6], "APPLIED")
            self.assertEqual(store.attempt(self.meta["write_attempt"])[9], "applied")
            self.assertEqual(store.attempt(self.meta["append_attempt"])[6], "DISPATCHING")
            unresolved_ids = {row[0] for row in store.attempt_history_page(status_class="unresolved", book=BOOK)}
            self.assertIn(self.meta["append_attempt"], unresolved_ids)
            self.assertIn(self.meta["gas_attempt"], unresolved_ids)
            self.assertEqual(store.attempt_reason(self.meta["append_attempt"]), "connection")
            self.assertEqual(store.attempt_stage(self.meta["append_attempt"]), "dispatch")
            self.assertEqual(
                store.publication_receipt(self.meta["pub_attempt"]),
                ("案件A", "cells", "shared/cells-1.json", "b" * 64, "PUBLISHED"),
            )
            self.assertEqual(
                store.gas_candidate_intent(self.meta["gas_attempt"])[:4],
                ("1" * 32, "2" * 64, "rel-1", "INTENT"),
            )
            self.assertEqual(
                db.execute("SELECT gid,name FROM managed WHERE book=?", (BOOK,)).fetchall(),
                [(20, "集計")],
            )
            self.assertEqual(
                db.execute("SELECT * FROM retry_attempts").fetchall(),
                [("retry-digest", self.meta["write_digest"], 1000)],
            )
            self.assertEqual(
                db.execute("SELECT prior_attempt_id,consumed_attempt_id,semantic_key "
                           "FROM new_append_authorizations").fetchall(),
                [(self.meta["prior_append"], self.meta["consumed_append"], self.meta["reentry_key"])],
            )
            self.assertTrue(any(row[1] == BOOK and row[2] == "取得" for row in store.history()))

            # Duplicate prevention preserved across both write digests and append:v2 keys.
            write_plan = self._write_plan()
            append_plan = self._append_plan()
            self.assertFalse(
                store.reserve_owned(self.meta["write_digest"], "att-other",
                                    self.meta["write_digest"], ["1"], book=BOOK)
            )
            self.assertIsNone(store.claim(write_plan))
            self.assertIsNotNone(store.duplicate(write_plan))
            self.assertEqual(
                store.append_history(BOOK, self.meta["append_key"]), ("unknown", None)
            )
            self.assertEqual(
                store.append_history(BOOK, self.meta["reentry_key"]),
                ("applied", self.meta["consumed_append"]),
            )
            self.assertFalse(
                store.reserve_owned("other-digest", "att-other", "other-digest", ["1"],
                                    append_key=self.meta["append_key"], book=BOOK)
            )
            self.assertIsNotNone(store.duplicate(append_plan))

            # New v7 veto tables exist, start empty, and operate normally.
            self.assertEqual(store.list_vetoes(BOOK), [])
            self.assertEqual(db.execute("SELECT count(*) FROM write_veto_members").fetchone(), (0,))
            store.reject_groups(write_plan, [1])
            self.assertEqual(store.blocked_groups(write_plan), [(1, (1,))])
            for digest, _ in store.list_vetoes(BOOK):  # Production release path.
                self.assertTrue(store.restore_veto(BOOK, digest))
            self.assertEqual(store.blocked_groups(write_plan), [])

    def test_read_only_installation_and_wal_v5_to_v6_to_v7(self):
        # Copy the genuine v0.5.1 access.Store DB (no retry_attempts, no write_vetoes*).
        self._copy_sqlite(self.readonly_template, self.path)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            with db:
                db.execute("UPDATE books SET title='閲覧専用WAL' WHERE book=?", (BOOK,))
            self.assertNotIn("retry_attempts", migration.tables(db))
            self.assertNotIn("write_vetoes", migration.tables(db))
            self.assertNotIn("write_veto_members", migration.tables(db))
            saved_v5 = migration.migrate(self.folder)

        with closing(sqlite3.connect(saved_v5)) as old:
            self.assertEqual(old.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertEqual(
                old.execute("SELECT title FROM books WHERE book=?", (BOOK,)).fetchone(),
                ("閲覧専用WAL",),
            )
            self.assertNotIn("retry_attempts", migration.tables(old))
            self.assertNotIn("write_vetoes", migration.tables(old))
            self.assertNotIn("write_veto_members", migration.tables(old))

        with closing(sqlite3.connect(self.path)) as v6:
            self.assertEqual(v6.execute("PRAGMA user_version").fetchone(), (6,))
            self.assertIn("retry_attempts", migration.tables(v6))
            self.assertIn("write_vetoes", migration.tables(v6))
            self.assertIn("write_veto_members", migration.tables(v6))

        saved_v6 = migration_v7.migrate(self.folder)
        with closing(sqlite3.connect(saved_v6)) as backup_v6:
            self.assertEqual(backup_v6.execute("PRAGMA user_version").fetchone(), (6,))

        ro_store = access.Store(self.path)
        with closing(ro_store.db):
            self.assertTrue(ro_store.paused())
            self.assertEqual(ro_store.rules(BOOK)["structure"], ("許可", 0))
            self.assertEqual(ro_store.mode(BOOK, "edit"), "禁止")
            self.assertEqual(ro_store.disclosure(BOOK), "full")
            self.assertEqual(ro_store.auto_disclosure(BOOK), "limited")
            self.assertEqual(ro_store.book_title(BOOK), "閲覧専用WAL")
            self.assertEqual(ro_store.attempt(self.meta["readonly"]["attempt"])[6], "PUBLISHED")
            ro_store.set_paused(False)
            self.assertEqual(ro_store.mode(BOOK, "structure"), "許可")

        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        with self.assertRaises(ValueError):
            migration_v7.migrate(self.folder)

    def test_busy_or_unsupported_history_is_untouched(self):
        with access.exclusive(self.folder), self.assertRaises(access.Busy):
            migration.migrate(self.folder)
        original = self.path.read_bytes()
        for sql in (
            "PRAGMA user_version=4",
            "PRAGMA user_version=6",
            "PRAGMA user_version=7",
            "DROP TABLE rules",
            "DROP TABLE legacy_job_aliases",
            "CREATE TABLE write_vetoes (book TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL, PRIMARY KEY(book, digest))",
            "CREATE TABLE write_veto_members (book TEXT NOT NULL, digest TEXT NOT NULL, member TEXT NOT NULL, PRIMARY KEY(book, digest, member))",
            "CREATE VIEW unexpected_view AS SELECT 1",
            "CREATE TRIGGER unexpected_trigger BEFORE DELETE ON books BEGIN SELECT 1; END",
            "ALTER TABLE books ADD COLUMN extra TEXT",
            f"INSERT INTO legacy_job_aliases VALUES('old','canon','{BOOK}',1,1)",
            "INSERT INTO reservations VALUES('unknown')",
            "UPDATE append_reservations SET semantic_key='append:v1:old'",
            "UPDATE append_attempts SET semantic_key='append:v1:old'",
            "UPDATE new_append_authorizations SET semantic_key='append:v1:old'",
            f"INSERT INTO jobs VALUES('legacy-write','{BOOK}',1,'適用済み','edit')",
        ):
            with self.subTest(sql=sql):
                self.path.write_bytes(original)
                with closing(sqlite3.connect(self.path)) as db:
                    db.executescript(sql)
                before = self.path.read_bytes()
                with self.assertRaises(ValueError):
                    migration.migrate(self.folder)
                self.assertEqual(self.path.read_bytes(), before)

    def test_refuses_to_migrate_through_a_hard_link(self):
        alias = self.folder / "alias.sqlite"
        os.link(self.path, alias)
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        with closing(sqlite3.connect(alias)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (5,))

    def test_failure_after_copy_rolls_back(self):
        with patch.object(migration, "check", side_effect=[None, None, sqlite3.DatabaseError]):
            with self.assertRaises(sqlite3.DatabaseError):
                migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertIn("legacy_job_aliases", migration.tables(db))
            self.assertNotIn("write_vetoes", migration.tables(db))
            self.assertEqual(
                db.execute("SELECT mode FROM rules WHERE action='edit'").fetchone(), ("禁止",)
            )
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE rules SET mode='確認'")
        backups = list(self.folder.glob("backup-v5-*"))
        self.assertEqual(len(backups), 1)
        self.assertFalse((backups[0] / "history.sqlite").exists())
        self.assertTrue((backups[0] / "incomplete.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
