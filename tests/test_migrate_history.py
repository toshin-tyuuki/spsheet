"""One-shot migration (scripts/migrate_history.py) from synthetic v5/v6/v7 DBs."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from decimal import Decimal
import hashlib

from scripts import migrate_history as migration
from spsheet_core import access
from spsheet_write import engine
from spsheet_write.changes import ChangePlan
from spsheet_write.engine import Store

BOOK = "syntheticBookForMigrationTest000000001"


def _fresh_history(path):
    store = access.Store(path)
    store.db.close()
    return path


def _sql(path, script, *params):
    with closing(sqlite3.connect(path)) as db:
        with db:
            db.execute(script, params) if params else db.executescript(script)


def _legacy_v7(path):
    """A v7 DB in the old shape, carrying legacy disclosure/append rows."""
    _fresh_history(path)
    _sql(path, f"""
        DELETE FROM settings WHERE name='{migration.MIGRATED_MARKER}';
        CREATE TABLE disclosures (book TEXT PRIMARY KEY, level TEXT NOT NULL CHECK(level IN ('limited','full')));
        INSERT INTO disclosures VALUES('book-full','full');
        INSERT INTO disclosure_prefs VALUES('book-full','full');
        INSERT INTO disclosures VALUES('book-independent','limited');
        INSERT INTO disclosure_prefs VALUES('book-independent','full');
        INSERT INTO settings VALUES('auto_full_independent:book-independent',1);
        INSERT INTO disclosures VALUES('book-inconsistent','limited');
        INSERT INTO disclosure_prefs VALUES('book-inconsistent','full');
        INSERT INTO disclosures VALUES('book-limited-auto','full');
        INSERT INTO disclosure_prefs VALUES('book-limited-auto','limited');
        INSERT INTO settings VALUES('header_tab_names:book-limited-auto',0);
        INSERT INTO rules VALUES('book-full','structure','許可',0);
        INSERT INTO settings VALUES('paused',1);
    """)
    return path


def _attempt(path, attempt_id, state, effect, book=BOOK, selected_count=1):
    _sql(path, "INSERT INTO attempts VALUES(?,NULL,NULL,?,1000,'write',?,?,0,?,?)",
         attempt_id, book, state, selected_count, effect, "")


def _legacy_v2_key(book, gid_rows):
    """The pre-v3 key: rows hashed in proposal order, tab order untouched."""
    rows = []
    for gid, values in gid_rows:
        normalized = []
        for value in values:
            if type(value) is bool:
                normalized.append(["bool", value])
            elif type(value) in (int, float):
                number = Decimal(str(value))
                normalized.append(["number", "0" if number.is_zero() else format(number.normalize(), "f")])
            else:
                normalized.append(["string", value])
        rows.append([gid, normalized])
    body = json.dumps([["book", book], *rows], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "append:v2:" + hashlib.sha256(body).hexdigest()


def _settings(path):
    with closing(sqlite3.connect(path)) as db:
        return dict(db.execute("SELECT name,value FROM settings"))


class HistoryMigrationTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"

    def _version(self, path=None):
        with closing(sqlite3.connect(path or self.path)) as db:
            return db.execute("PRAGMA user_version").fetchone()[0]

    def test_v7_legacy_materializes_effective_values(self):
        _legacy_v7(self.path)
        saved, saved_releases = migration.migrate(self.folder)
        self.assertIsNone(saved_releases)
        self.assertEqual(saved.name, "history.sqlite")
        self.assertEqual(self._version(saved), 7)
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(saved))
        self.assertEqual(self._version(), 7)
        settings = _settings(self.path)
        self.assertEqual(settings[migration.MIGRATED_MARKER], 1)
        self.assertNotIn("auto_full_independent:book-independent", settings)
        # The ceiling table and the dedicated tab-name rows are discarded:
        # registered ranges now follow the structure auto approval.
        self.assertFalse([name for name in settings if name.startswith("header_tab_names:")])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='disclosures'").fetchone())
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-full"), "full")
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.auto_disclosure("book-inconsistent"), "limited")
            self.assertEqual(store.auto_disclosure("book-limited-auto"), "limited")
            self.assertTrue(store.paused())
            self.assertEqual(store.mode("book-full", "structure"), "確認")  # paused
            store.set_paused(False)
            self.assertEqual(store.mode("book-full", "structure"), "許可")

    def test_rerun_is_idempotent(self):
        _legacy_v7(self.path)
        migration.migrate(self.folder)
        before = self.path.read_bytes()
        migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)
        # The materialized explicit values must not be recomputed on rerun.
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.auto_disclosure("book-inconsistent"), "limited")

    def test_already_migrated_discards_only_leftover_rows(self):
        _legacy_v7(self.path)
        migration.migrate(self.folder)
        # A leftover ceiling table and tab-name row (as an older migrated DB
        # could still carry) are discarded without recomputing stored values.
        _sql(self.path, """
            CREATE TABLE disclosures (book TEXT PRIMARY KEY, level TEXT NOT NULL);
            INSERT INTO disclosures VALUES('book-independent','limited');
            INSERT INTO settings VALUES('header_tab_names:book-full',1);
        """)
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='disclosures'").fetchone())
        self.assertFalse([n for n in _settings(self.path) if n.startswith("header_tab_names:")])
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.auto_disclosure("book-inconsistent"), "limited")

    def test_v6_migrates_to_current(self):
        _legacy_v7(self.path)
        _sql(self.path, "PRAGMA user_version=6")
        migration.migrate(self.folder)
        self.assertEqual(self._version(), 7)
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.mode("book-full", "structure"), "確認")

    def test_v6_without_auxiliary_tables_migrates(self):
        _legacy_v7(self.path)
        _sql(self.path, """
            PRAGMA user_version=6;
            DROP TABLE write_vetoes;
            DROP TABLE write_veto_labels;
            DROP TABLE write_veto_members;
            DROP TABLE retry_attempts;
        """)
        migration.migrate(self.folder)
        self.assertEqual(self._version(), 7)
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.list_vetoes("book-full"), [])
            self.assertEqual(store.db.execute("SELECT count(*) FROM retry_attempts").fetchone(), (0,))

    def test_v5_synthetic_migrates_in_one_run(self):
        _legacy_v7(self.path)
        _sql(self.path, """
            CREATE TABLE legacy_job_aliases (digest TEXT, canonical TEXT, book TEXT, created INTEGER, seen INTEGER);
            DROP TABLE write_vetoes;
            DROP TABLE write_veto_labels;
            DROP TABLE write_veto_members;
            DROP TABLE retry_attempts;
            INSERT INTO settings VALUES('v4_write_guard',0);
            PRAGMA user_version=5;
        """)
        saved, _ = migration.migrate(self.folder)
        self.assertEqual(self._version(saved), 5)
        self.assertEqual(self._version(), 7)
        with closing(sqlite3.connect(self.path)) as db:
            names = {n for n, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertIn("write_vetoes", names)
            self.assertNotIn("legacy_job_aliases", names)
            self.assertNotIn("disclosures", names)
            self.assertIsNone(db.execute(
                "SELECT 1 FROM settings WHERE name='v4_write_guard'").fetchone())
        store = Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.auto_disclosure("book-inconsistent"), "limited")
            self.assertTrue(store.paused())

    def test_unresolved_v2_append_stops_without_changes(self):
        _legacy_v7(self.path)
        key = "append:v2:" + "a" * 64
        _attempt(self.path, "att-unresolved", "DISPATCHING", "unknown")
        _sql(self.path, "INSERT INTO append_reservations VALUES(?,?,?,?,?,?)",
             key, "att-unresolved", "proposal", "digest", '["1"]', BOOK)
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.folder.glob("backup-*")), [])

    def test_resolved_v2_append_converts_to_v3(self):
        _legacy_v7(self.path)
        digest = "b" * 64
        key_v2, key_v3 = "append:v2:" + digest, "append:v3:" + digest
        _attempt(self.path, "att-applied", "APPLIED", "applied")
        _sql(self.path, """
            INSERT INTO append_attempts VALUES('att-applied','%s','%s',1001)
        """ % (BOOK, key_v2))
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT semantic_key FROM append_attempts").fetchall(),
                             [(key_v3,)])
        store = Store(self.path)
        with closing(store.db):
            self.assertEqual(store.append_history(BOOK, key_v3), ("applied", "att-applied"))

    def test_single_operation_v2_key_migrates_to_the_canonical_key(self):
        # One submitted operation is one append on one tab, so proposal order
        # already is canonical order: the migrated digest must be the v3 key a
        # fresh equivalent proposal (1.0 for 1) computes, and re-applying the
        # same append is stopped by the semantic key as before the migration.
        _legacy_v7(self.path)
        plan = ChangePlan(BOOK, "追記", {"明細": 0},
                          [{"op": "append", "sheet": "明細", "values": [[1], ["a"]]}])
        canonical = engine.append_keys(plan)[0]
        _attempt(self.path, "att-single", "APPLIED", "applied")
        _sql(self.path, "INSERT INTO append_attempts VALUES(?,?,?,?)",
             "att-single", BOOK, "append:v2:" + canonical.removeprefix("append:v3:"), 1001)
        _sql(self.path, "INSERT INTO rules VALUES(?,?,?,0)", BOOK, "append", "許可")
        migration.migrate(self.folder)
        alias = ChangePlan(BOOK, "追記", {"明細": 0},
                           [{"op": "append", "sheet": "明細", "values": [[1.0], ["a"]]}])
        self.assertEqual(engine.append_keys(alias)[0], canonical)
        store = Store(self.path)
        with closing(store.db):
            self.assertEqual(store.append_history(BOOK, canonical), ("applied", "att-single"))
            store.set_paused(False)
            self.assertEqual(store.mode(BOOK, "append"), "許可")  # provable: no tightening
            # The deliberate identical re-entry keeps working on the restored key.
            self.assertIsNotNone(store.claim_new_append(alias, "att-single"))

    def test_multi_operation_applied_v2_key_tightens_append_to_confirmation(self):
        # Two tabs in non-canonical proposal order: the canonical digest cannot
        # be recomputed from the stored digest, so migration keeps the digest
        # for history and tightens the book's append rule to manual review
        # instead of pretending the key is canonical or stopping the migration.
        _legacy_v7(self.path)
        plan = ChangePlan(BOOK, "追記", {"集計": 1, "明細": 0}, [
            {"op": "append", "sheet": "集計", "values": [[2]]},
            {"op": "append", "sheet": "明細", "values": [[1]]}])
        v2 = _legacy_v2_key(BOOK, [(1, [2]), (0, [1])])
        canonical = engine.append_keys(plan)[0]
        self.assertNotEqual(v2.removeprefix("append:v2:"), canonical.removeprefix("append:v3:"))
        _attempt(self.path, "att-multi", "APPLIED", "applied", selected_count=2)
        _sql(self.path, "INSERT INTO append_attempts VALUES(?,?,?,?)",
             "att-multi", BOOK, v2, 1001)
        _sql(self.path, "INSERT INTO rules VALUES(?,?,?,0)", BOOK, "append", "許可")
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT semantic_key FROM append_attempts").fetchall(),
                             [("append:v3:" + v2.removeprefix("append:v2:"),)])
            self.assertEqual(db.execute(
                "SELECT mode,expires FROM rules WHERE book=? AND action='append'", (BOOK,)).fetchone(),
                ("確認", 0))
        store = Store(self.path)
        with closing(store.db):
            store.set_paused(False)
            self.assertEqual(store.mode(BOOK, "append"), "確認")
            self.assertEqual(store.decide(plan), "確認")  # automatic append stops here
            # The semantic key itself cannot be restored for this key, and the
            # deliberate re-entry authorization stays unavailable (safe side).
            self.assertEqual(store.append_history(BOOK, canonical), ("none", None))
            self.assertIsNone(store.claim_new_append(plan, "att-multi"))

    def test_multi_operation_rejected_v2_key_does_not_tighten_append(self):
        _legacy_v7(self.path)
        v2 = _legacy_v2_key(BOOK, [(1, [2]), (0, [1])])
        _attempt(self.path, "att-rejected", "REJECTED_NOT_APPLIED", "none", selected_count=2)
        _sql(self.path, "INSERT INTO append_attempts VALUES(?,?,?,?)",
             "att-rejected", BOOK, v2, 1001)
        _sql(self.path, "INSERT INTO rules VALUES(?,?,?,0)", BOOK, "append", "許可")
        migration.migrate(self.folder)
        store = Store(self.path)
        with closing(store.db):
            store.set_paused(False)
            self.assertEqual(store.mode(BOOK, "append"), "許可")
            self.assertEqual(store.append_history(
                BOOK, "append:v3:" + v2.removeprefix("append:v2:")), ("rejected", "att-rejected"))

    def test_v2_v3_collision_stops_without_changes(self):
        _legacy_v7(self.path)
        digest = "c" * 64
        _attempt(self.path, "att-old", "APPLIED", "applied")
        _attempt(self.path, "att-new", "APPLIED", "applied")
        _sql(self.path, f"""
            INSERT INTO append_reservations VALUES('append:v2:{digest}','att-old','p','d','[]','{BOOK}');
            INSERT INTO append_reservations VALUES('append:v3:{digest}','att-new','p','d','[]','{BOOK}');
        """)
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)

    def test_memberless_legacy_veto_removed_others_kept(self):
        _legacy_v7(self.path)
        legacy_digest, gas_digest = "d" * 64, "e" * 64
        _sql(self.path, f"""
            INSERT INTO write_vetoes VALUES('{BOOK}','{legacy_digest}',100);
            INSERT INTO write_veto_labels VALUES('{BOOK}','{legacy_digest}','明細：write');
            INSERT INTO write_vetoes VALUES('{BOOK}','{gas_digest}',101);
            INSERT INTO write_veto_labels VALUES('{BOOK}','{gas_digest}','GAS：Code.gs');
            INSERT INTO write_vetoes VALUES('{BOOK}','read:structure',102);
            INSERT INTO write_veto_labels VALUES('{BOOK}','read:structure','数式・設定の取得');
            INSERT INTO write_vetoes VALUES('{BOOK}','memberful',103);
            INSERT INTO write_veto_members VALUES('{BOOK}','memberful','op-1');
        """)
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            kept = {d for d, in db.execute("SELECT digest FROM write_vetoes WHERE book=?", (BOOK,))}
            labels = {d for d, in db.execute("SELECT digest FROM write_veto_labels WHERE book=?", (BOOK,))}
        self.assertEqual(kept, {gas_digest, "read:structure", "memberful"})
        self.assertEqual(labels, {gas_digest, "read:structure"})

    def test_unsupported_version_and_hard_link_are_untouched(self):
        _legacy_v7(self.path)
        _sql(self.path, "PRAGMA user_version=4")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)

        _sql(self.path, "PRAGMA user_version=7")
        alias = self.folder / "alias.sqlite"
        os.link(self.path, alias)
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)

    def test_missing_history_and_busy(self):
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        _legacy_v7(self.path)
        before = self.path.read_bytes()
        with access.exclusive(self.folder), self.assertRaises(access.Busy):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)

    def test_failure_during_apply_rolls_back(self):
        _legacy_v7(self.path)
        with patch.object(migration, "_apply_semantics", side_effect=RuntimeError("synthetic")):
            with self.assertRaises(RuntimeError):
                migration.migrate(self.folder)
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(self.path))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute(
                "SELECT auto_level FROM disclosure_prefs WHERE book='book-inconsistent'"
            ).fetchone(), ("full",))


class ReleasesMigrationTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        self.releases = self.folder / "releases.sqlite"
        _legacy_v7(self.path)
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proj"
        self.project.mkdir()
        self.identity = "project-" + "ab" * 16
        (self.project / ".spsheet-project-id").write_text(self.identity + "\n", encoding="ascii")
        self.legacy = os.path.normcase(str(self.project.absolute()))
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.executescript("""
                    CREATE TABLE gas_originals (path TEXT PRIMARY KEY, files TEXT);
                    CREATE TABLE project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL);
                    CREATE TABLE name_index (project TEXT, slot TEXT, entries TEXT,
                                             PRIMARY KEY(project, slot));
                """)
                db.execute("INSERT INTO gas_originals VALUES('old-folder',?)",
                           (json.dumps({"Code.gs": "a" * 64}),))
                db.execute("INSERT INTO gas_originals VALUES('new-folder',?)",
                           (json.dumps({"files": {"Code.gs": "b" * 64},
                                        "revealed_books": ["book-1"]}),))
                db.execute("INSERT INTO gas_originals VALUES('broken','not json')")
                db.execute("INSERT INTO project_keys VALUES(?,?)", (self.legacy, b"k" * 32))
                db.execute("INSERT INTO name_index VALUES(?,?,?)",
                           (self.legacy, "sheets", json.dumps({"digest-1": "label-1"})))

    def _releases(self):
        with closing(sqlite3.connect(self.releases)) as db:
            return {
                "gas": dict(db.execute("SELECT path,files FROM gas_originals")),
                "keys": dict(db.execute("SELECT project,key FROM project_keys")),
                "index": {(p, s): json.loads(e) for p, s, e in
                          db.execute("SELECT project,slot,entries FROM name_index")},
            }

    def test_old_gas_records_invalidated_and_pseudonyms_moved(self):
        _saved, saved_releases = migration.migrate(self.folder)
        self.assertIsNotNone(saved_releases)
        self.assertTrue(saved_releases.is_file())
        state = self._releases()
        # Old-format and malformed records are gone (re-share required); the
        # current record and its shared files are untouched.
        self.assertEqual(set(state["gas"]), {"new-folder"})
        self.assertEqual(state["keys"], {self.identity: b"k" * 32})
        self.assertEqual(state["index"], {(self.identity, "sheets"): {"digest-1": "label-1"}})
        # Backup kept the old-format row.
        with closing(sqlite3.connect(saved_releases)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM gas_originals").fetchone(), (3,))
        # Rerun is a no-op for the registry.
        migration.migrate(self.folder)
        self.assertEqual(self._releases(), state)

    def test_missing_marker_is_created_and_rows_moved(self):
        (self.project / ".spsheet-project-id").unlink()
        migration.migrate(self.folder)
        state = self._releases()
        (((identity, _slot), entries),) = [item for item in state["index"].items()]
        self.assertEqual(entries, {"digest-1": "label-1"})
        self.assertEqual(state["keys"], {identity: b"k" * 32})
        self.assertEqual((self.project / ".spsheet-project-id").read_text(encoding="ascii").strip(),
                         identity)

    def test_key_conflict_stops_both_databases(self):
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO project_keys VALUES(?,?)", (self.identity, b"x" * 32))
        before_history = self.path.read_bytes()
        before_releases = self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before_history)
        self.assertEqual(self.releases.read_bytes(), before_releases)

    def test_missing_project_folder_stops(self):
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO project_keys VALUES(?,?)",
                           (os.path.normcase(str((self.folder / "gone").absolute())), b"z" * 32))
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(self.path))


if __name__ == "__main__":
    unittest.main()
