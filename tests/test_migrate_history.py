"""One-shot migration (scripts/migrate_history.py) from synthetic v5/v6/v7 DBs."""

import functools
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from spsheet_core import access
from spsheet_write import engine
from spsheet_write.changes import ChangePlan
from spsheet_write.engine import Store

from scripts import migrate_history as migration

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
    path.write_bytes(_legacy_v7_bytes())
    return path


@functools.cache
def _legacy_v7_bytes():
    with tempfile.TemporaryDirectory() as folder:
        return _build_legacy_v7(Path(folder) / "history.sqlite").read_bytes()


def _build_legacy_v7(path):
    _fresh_history(path)
    _sql(
        path,
        f"""
        DROP TABLE write_attempt_pre_values;
        PRAGMA user_version=7;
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
    """,
    )
    return path


def _legacy_v5(path):
    """A v0.5.1 (user_version=5) DB: no post-v5 tables at all.

    v0.5.1 created neither the veto tables nor write_attempt_pre_values,
    attempt_proposals, write_attempt_undo_snapshots or write_undo_links in the history DB;
    retry_attempts (from the write engine) may also be absent.
    """
    _legacy_v7(path)
    _sql(
        path,
        """
        CREATE TABLE legacy_job_aliases (digest TEXT, canonical TEXT, book TEXT, created INTEGER, seen INTEGER);
        DROP TABLE write_vetoes;
        DROP TABLE write_veto_labels;
        DROP TABLE write_veto_members;
        DROP TABLE retry_attempts;
        DROP TABLE attempt_proposals;
        DROP TABLE write_attempt_undo_snapshots;
        DROP TABLE write_undo_links;
        INSERT INTO settings VALUES('v4_write_guard',0);
        PRAGMA user_version=5;
    """,
    )
    return path


def _attempt(path, attempt_id, state, effect, book=BOOK, selected_count=1):
    _sql(
        path,
        "INSERT INTO attempts VALUES(?,NULL,NULL,?,1000,'write',?,?,0,?,?)",
        attempt_id,
        book,
        state,
        selected_count,
        effect,
        "",
    )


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
        self.assertEqual(self._version(), 8)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM write_attempt_pre_values").fetchone(), (0,))
        settings = _settings(self.path)
        self.assertEqual(settings[migration.MIGRATED_MARKER], 1)
        self.assertNotIn("auto_full_independent:book-independent", settings)
        # The ceiling table and the dedicated tab-name rows are discarded:
        # registered ranges now follow the structure auto approval.
        self.assertFalse([name for name in settings if name.startswith("header_tab_names:")])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='disclosures'").fetchone()
            )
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
        backups = list(self.folder.glob("backup-*"))
        self.assertEqual(migration.migrate(self.folder), (None, None))
        self.assertEqual(list(self.folder.glob("backup-*")), backups)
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
        _sql(
            self.path,
            """
            CREATE TABLE disclosures (book TEXT PRIMARY KEY, level TEXT NOT NULL);
            INSERT INTO disclosures VALUES('book-independent','limited');
            INSERT INTO settings VALUES('header_tab_names:book-full',1);
        """,
        )
        self.assertIsNotNone(migration.migrate(self.folder)[0])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(
                db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='disclosures'").fetchone()
            )
        self.assertFalse([n for n in _settings(self.path) if n.startswith("header_tab_names:")])
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.auto_disclosure("book-inconsistent"), "limited")

    def test_v6_migrates_to_current(self):
        _legacy_v7(self.path)
        _sql(self.path, "PRAGMA user_version=6")
        migration.migrate(self.folder)
        self.assertEqual(self._version(), 8)
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.mode("book-full", "structure"), "確認")

    def test_v6_without_auxiliary_tables_migrates(self):
        _legacy_v7(self.path)
        _sql(
            self.path,
            """
            PRAGMA user_version=6;
            DROP TABLE write_vetoes;
            DROP TABLE write_veto_labels;
            DROP TABLE write_veto_members;
            DROP TABLE retry_attempts;
        """,
        )
        migration.migrate(self.folder)
        self.assertEqual(self._version(), 8)
        store = access.Store(self.path)
        with closing(store.db):
            self.assertEqual(store.list_vetoes("book-full"), [])
            self.assertEqual(store.db.execute("SELECT count(*) FROM retry_attempts").fetchone(), (0,))

    def test_v5_synthetic_migrates_in_one_run(self):
        # A faithful v0.5.1 DB has no attempt_proposals /
        # write_attempt_undo_snapshots; migration must not require them.
        _legacy_v5(self.path)
        saved, _ = migration.migrate(self.folder)
        self.assertEqual(self._version(saved), 5)
        self.assertEqual(self._version(), 8)
        with closing(sqlite3.connect(self.path)) as db:
            names = {n for (n,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            self.assertIn("write_vetoes", names)
            self.assertIn("write_attempt_pre_values", names)
            self.assertIn("write_attempt_undo_snapshots", names)
            self.assertIn("attempt_proposals", names)
            self.assertNotIn("legacy_job_aliases", names)
            self.assertNotIn("disclosures", names)
            self.assertIsNone(db.execute("SELECT 1 FROM settings WHERE name='v4_write_guard'").fetchone())
        store = Store(self.path)
        with closing(store.db):
            self.assertEqual(store.auto_disclosure("book-independent"), "full")
            self.assertEqual(store.auto_disclosure("book-inconsistent"), "limited")
            self.assertTrue(store.paused())

    def test_v5_deviation_from_v051_shape_stops_without_changes(self):
        # Not requiring the post-v5 tables must not loosen the exact
        # v0.5.1 shape check: missing/extra tables and column drift stop.
        cases = (
            ("missing_shared_table", "DROP TABLE books"),
            ("unknown_extra_table", "CREATE TABLE unexpected_probe (x TEXT)"),
            (
                "post_v5_table_present",
                "CREATE TABLE attempt_proposals (attempt_id TEXT PRIMARY KEY "
                "REFERENCES attempts(attempt_id), project TEXT NOT NULL, file TEXT NOT NULL)",
            ),
            ("column_drift", "DROP TABLE books; CREATE TABLE books (book TEXT PRIMARY KEY)"),
        )
        for name, mutate in cases:
            with self.subTest(name=name):
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                path = folder / "history.sqlite"
                _legacy_v5(path)
                _sql(path, mutate)
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    migration.migrate(folder)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(folder.glob("backup-*")), [])

    def test_v6_v7_v8_core_column_drift_stops_without_changes(self):
        # The v6/v7/v8 paths advance the version without rebuilding, so a
        # core table whose columns drifted from the current template must
        # stop the migration untouched, at the same level as v5.
        for version in (6, 7, 8):
            with self.subTest(version=version):
                folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
                path = folder / "history.sqlite"
                _legacy_v7(path)
                _sql(
                    path,
                    f"""
                    PRAGMA user_version={version};
                    DROP TABLE books;
                    CREATE TABLE books (book TEXT PRIMARY KEY);
                """,
                )
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    migration.migrate(folder)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(list(folder.glob("backup-*")), [])

    def test_disclosure_materialization_bumps_only_changed_books(self):
        # Materializing the legacy effective disclosure pref bumps the book
        # policy revision only where the stored pref actually changes: the
        # book pinned at limited by its ceiling (full -> limited) and a
        # ceiling-only book gaining a limited row change; books whose pref
        # already equals the effective value keep their revision.
        _legacy_v7(self.path)
        _sql(
            self.path,
            """
            INSERT INTO policy_rev VALUES('book-inconsistent',5);
            INSERT INTO policy_rev VALUES('book-full',3);
            INSERT INTO disclosures VALUES('book-ceiling-only','full');
        """,
        )
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            revs = dict(db.execute("SELECT book,rev FROM policy_rev"))
            prefs = dict(db.execute("SELECT book,auto_level FROM disclosure_prefs"))
        self.assertEqual(revs.get("book-inconsistent"), 6)
        self.assertEqual(revs.get("book-full"), 3)
        self.assertNotIn("book-independent", revs)
        self.assertNotIn("book-limited-auto", revs)
        self.assertEqual(revs.get("book-ceiling-only"), 1)
        self.assertEqual(prefs["book-ceiling-only"], "limited")
        self.assertEqual(prefs["book-inconsistent"], "limited")

    def test_unresolved_v2_append_stops_without_changes(self):
        _legacy_v7(self.path)
        key = "append:v2:" + "a" * 64
        _attempt(self.path, "att-unresolved", "DISPATCHING", "unknown")
        _sql(
            self.path,
            "INSERT INTO append_reservations VALUES(?,?,?,?,?,?)",
            key,
            "att-unresolved",
            "proposal",
            "digest",
            '["1"]',
            BOOK,
        )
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
        _sql(
            self.path,
            """
            INSERT INTO append_attempts VALUES('att-applied','%s','%s',1001)
        """
            % (BOOK, key_v2),
        )
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT semantic_key FROM append_attempts").fetchall(), [(key_v3,)])
        store = Store(self.path)
        with closing(store.db):
            self.assertEqual(store.append_history(BOOK, key_v3), ("applied", "att-applied"))

    def test_single_operation_v2_key_migrates_to_the_canonical_key(self):
        # One submitted operation is one append on one tab, so proposal order
        # already is canonical order: the migrated digest must be the v3 key a
        # fresh equivalent proposal (1.0 for 1) computes, and re-applying the
        # same append is stopped by the semantic key as before the migration.
        _legacy_v7(self.path)
        plan = ChangePlan(BOOK, "追記", {"明細": 0}, [{"op": "append", "sheet": "明細", "values": [[1], ["a"]]}])
        canonical = engine.append_keys(plan)[0]
        _attempt(self.path, "att-single", "APPLIED", "applied")
        _sql(
            self.path,
            "INSERT INTO append_attempts VALUES(?,?,?,?)",
            "att-single",
            BOOK,
            "append:v2:" + canonical.removeprefix("append:v3:"),
            1001,
        )
        _sql(self.path, "INSERT INTO rules VALUES(?,?,?,0)", BOOK, "append", "許可")
        migration.migrate(self.folder)
        alias = ChangePlan(BOOK, "追記", {"明細": 0}, [{"op": "append", "sheet": "明細", "values": [[1.0], ["a"]]}])
        self.assertEqual(engine.append_keys(alias)[0], canonical)
        store = Store(self.path)
        with closing(store.db):
            self.assertEqual(store.append_history(BOOK, canonical), ("applied", "att-single"))
            store.set_paused(False)
            self.assertEqual(store.mode(BOOK, "append"), "許可")  # provable: no tightening
            # The deliberate identical re-entry keeps working on the restored key:
            # claim the screen attempt, then record the screen permission for it.
            digest = store.claim_duplicate_review(alias)
            self.assertIsNotNone(digest)
            self.assertEqual(
                store.authorize_duplicate_append(store.attempt_for(digest), alias, "att-single"), canonical
            )

    def test_multi_operation_applied_v2_key_tightens_append_to_confirmation(self):
        # Two tabs in non-canonical proposal order: the canonical digest cannot
        # be recomputed from the stored digest, so migration keeps the digest
        # for history and tightens the book's append rule to manual review
        # instead of pretending the key is canonical or stopping the migration.
        _legacy_v7(self.path)
        plan = ChangePlan(
            BOOK,
            "追記",
            {"集計": 1, "明細": 0},
            [{"op": "append", "sheet": "集計", "values": [[2]]}, {"op": "append", "sheet": "明細", "values": [[1]]}],
        )
        v2 = _legacy_v2_key(BOOK, [(1, [2]), (0, [1])])
        canonical = engine.append_keys(plan)[0]
        self.assertNotEqual(v2.removeprefix("append:v2:"), canonical.removeprefix("append:v3:"))
        _attempt(self.path, "att-multi", "APPLIED", "applied", selected_count=2)
        _sql(self.path, "INSERT INTO append_attempts VALUES(?,?,?,?)", "att-multi", BOOK, v2, 1001)
        _sql(self.path, "INSERT INTO rules VALUES(?,?,?,0)", BOOK, "append", "許可")
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT semantic_key FROM append_attempts").fetchall(),
                [("append:v3:" + v2.removeprefix("append:v2:"),)],
            )
            self.assertEqual(
                db.execute("SELECT mode,expires FROM rules WHERE book=? AND action='append'", (BOOK,)).fetchone(),
                ("確認", 0),
            )
        store = Store(self.path)
        with closing(store.db):
            store.set_paused(False)
            self.assertEqual(store.mode(BOOK, "append"), "確認")
            self.assertEqual(store.decide(plan), "確認")  # automatic append stops here
            # The semantic key itself cannot be restored for this key, and the
            # deliberate re-entry authorization stays unavailable (safe side).
            self.assertEqual(store.append_history(BOOK, canonical), ("none", None))
            self.assertIsNone(store.claim_duplicate_review(plan))

    def test_multi_operation_rejected_v2_key_does_not_tighten_append(self):
        _legacy_v7(self.path)
        v2 = _legacy_v2_key(BOOK, [(1, [2]), (0, [1])])
        _attempt(self.path, "att-rejected", "REJECTED_NOT_APPLIED", "none", selected_count=2)
        _sql(self.path, "INSERT INTO append_attempts VALUES(?,?,?,?)", "att-rejected", BOOK, v2, 1001)
        _sql(self.path, "INSERT INTO rules VALUES(?,?,?,0)", BOOK, "append", "許可")
        migration.migrate(self.folder)
        store = Store(self.path)
        with closing(store.db):
            store.set_paused(False)
            self.assertEqual(store.mode(BOOK, "append"), "許可")
            self.assertEqual(
                store.append_history(BOOK, "append:v3:" + v2.removeprefix("append:v2:")), ("rejected", "att-rejected")
            )

    def test_v2_v3_collision_stops_without_changes(self):
        _legacy_v7(self.path)
        digest = "c" * 64
        _attempt(self.path, "att-old", "APPLIED", "applied")
        _attempt(self.path, "att-new", "APPLIED", "applied")
        _sql(
            self.path,
            f"""
            INSERT INTO append_reservations VALUES('append:v2:{digest}','att-old','p','d','[]','{BOOK}');
            INSERT INTO append_reservations VALUES('append:v3:{digest}','att-new','p','d','[]','{BOOK}');
        """,
        )
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before)

    def test_memberless_legacy_veto_removed_others_kept(self):
        _legacy_v7(self.path)
        legacy_digest, gas_digest = "d" * 64, "e" * 64
        _sql(
            self.path,
            f"""
            INSERT INTO write_vetoes VALUES('{BOOK}','{legacy_digest}',100);
            INSERT INTO write_veto_labels VALUES('{BOOK}','{legacy_digest}','明細：write');
            INSERT INTO write_vetoes VALUES('{BOOK}','{gas_digest}',101);
            INSERT INTO write_veto_labels VALUES('{BOOK}','{gas_digest}','GAS：Code.gs');
            INSERT INTO write_vetoes VALUES('{BOOK}','read:structure',102);
            INSERT INTO write_veto_labels VALUES('{BOOK}','read:structure','数式・設定の取得');
            INSERT INTO write_vetoes VALUES('{BOOK}','memberful',103);
            INSERT INTO write_veto_members VALUES('{BOOK}','memberful','op-1');
        """,
        )
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            kept = {d for (d,) in db.execute("SELECT digest FROM write_vetoes WHERE book=?", (BOOK,))}
            labels = {d for (d,) in db.execute("SELECT digest FROM write_veto_labels WHERE book=?", (BOOK,))}
        self.assertEqual(kept, {gas_digest, "read:structure", "memberful"})
        self.assertEqual(labels, {gas_digest, "read:structure"})

    def test_legacy_veto_check_matches_access_body_check(self):
        # The migration mirror and the body check must agree on every
        # (digest, label) pair; changing either side alone fails here.
        self.assertEqual(migration.MIGRATED_MARKER, access.MIGRATED_MARKER)
        valid = "a" * 64
        digests = [valid, "A" * 64, "a" * 63, "a" * 65, "g" * 64, "", None]
        labels = [
            None,
            "",
            "明細：write",
            "GAS：Code.gs",
            "GAS：Code",
            "GAS：a.b：c",
            "gas：Code.gs",
            *access.Store.READ_VETOES.values(),
        ]
        for digest in digests:
            for label in labels:
                with self.subTest(digest=digest, label=label):
                    self.assertEqual(
                        access._is_legacy_veto(digest, label), migration._is_legacy_sheets_veto(digest, label)
                    )
        # Pin the shared semantics, not only the agreement between the two.
        self.assertTrue(migration._is_legacy_sheets_veto(valid, "明細：write"))
        self.assertTrue(migration._is_legacy_sheets_veto(valid, None))
        self.assertFalse(migration._is_legacy_sheets_veto(valid.upper(), "明細：write"))
        for label in access.Store.READ_VETOES.values():
            self.assertFalse(migration._is_legacy_sheets_veto(valid, label))
        self.assertFalse(migration._is_legacy_sheets_veto(valid, "GAS：Code.gs"))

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
            self.assertEqual(
                db.execute("SELECT auto_level FROM disclosure_prefs WHERE book='book-inconsistent'").fetchone(),
                ("full",),
            )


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
                db.execute("INSERT INTO gas_originals VALUES('old-folder',?)", (json.dumps({"Code.gs": "a" * 64}),))
                db.execute(
                    "INSERT INTO gas_originals VALUES('new-folder',?)",
                    (json.dumps({"files": {"Code.gs": "b" * 64}, "revealed_books": ["book-1"]}),),
                )
                db.execute("INSERT INTO gas_originals VALUES('broken','not json')")
                db.execute("INSERT INTO project_keys VALUES(?,?)", (self.legacy, b"k" * 32))
                db.execute(
                    "INSERT INTO name_index VALUES(?,?,?)", (self.legacy, "sheets", json.dumps({"digest-1": "label-1"}))
                )

    def _releases(self):
        with closing(sqlite3.connect(self.releases)) as db:
            return {
                "gas": dict(db.execute("SELECT path,files FROM gas_originals")),
                "keys": dict(db.execute("SELECT project,key FROM project_keys")),
                "index": {
                    (p, s): json.loads(e) for p, s, e in db.execute("SELECT project,slot,entries FROM name_index")
                },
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
        self.assertEqual((self.project / ".spsheet-project-id").read_text(encoding="ascii").strip(), identity)

    def test_created_marker_is_written_synced(self):
        (self.project / ".spsheet-project-id").unlink()
        with patch.object(migration.projects, "write_synced", wraps=migration.projects.write_synced) as synced:
            migration.migrate(self.folder)
        self.assertTrue(synced.called)
        identity = (self.project / ".spsheet-project-id").read_text(encoding="ascii").strip()
        self.assertEqual(self._releases()["keys"], {identity: b"k" * 32})

    def test_interrupted_marker_write_leaves_nothing_and_rerun_completes(self):
        marker = self.project / ".spsheet-project-id"
        marker.unlink()

        def write_half(stream, data):
            stream.write(data[: len(data) // 2])
            stream.flush()
            raise OSError("synthetic write failure")

        with patch.object(migration.projects, "write_synced", write_half), self.assertRaises(OSError):
            migration.migrate(self.folder)
        self.assertFalse(marker.exists())
        self.assertEqual(self._releases()["keys"], {self.legacy: b"k" * 32})
        migration.migrate(self.folder)
        identity = marker.read_text(encoding="ascii").strip()
        self.assertEqual(self._releases()["keys"], {identity: b"k" * 32})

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
                db.execute(
                    "INSERT INTO project_keys VALUES(?,?)",
                    (os.path.normcase(str((self.folder / "gone").absolute())), b"z" * 32),
                )
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(self.path))

    def _second_spelling(self):
        # Keep a second absolute spelling that reaches the same folder on all OSes.
        return os.path.join(str(self.project.parent), ".", self.project.name)

    def test_multiple_legacy_keys_merge_into_one_identity(self):
        legacy2 = self._second_spelling()
        self.assertNotEqual(legacy2, self.legacy)
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO project_keys VALUES(?,?)", (legacy2, b"k" * 32))
                db.execute("INSERT INTO project_keys VALUES(?,?)", (self.identity, b"k" * 32))
                db.execute(
                    "INSERT INTO name_index VALUES(?,?,?)",
                    (self.identity, "sheets", json.dumps({"digest-0": "label-0"})),
                )
                db.execute(
                    "INSERT INTO name_index VALUES(?,?,?)", (legacy2, "sheets", json.dumps({"digest-2": "label-2"}))
                )
                db.execute(
                    "INSERT INTO name_index VALUES(?,?,?)", (legacy2, "named", json.dumps({"digest-3": "label-3"}))
                )
        migration.migrate(self.folder)
        state = self._releases()
        self.assertEqual(state["keys"], {self.identity: b"k" * 32})
        self.assertEqual(
            state["index"],
            {
                (self.identity, "sheets"): {"digest-0": "label-0", "digest-1": "label-1", "digest-2": "label-2"},
                (self.identity, "named"): {"digest-3": "label-3"},
            },
        )

    def test_multiple_legacy_keys_without_identity_row_move_once(self):
        (self.project / ".spsheet-project-id").unlink()
        legacy2 = self._second_spelling()
        self.assertNotEqual(legacy2, self.legacy)
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO project_keys VALUES(?,?)", (legacy2, b"k" * 32))
                db.execute(
                    "INSERT INTO name_index VALUES(?,?,?)", (legacy2, "named", json.dumps({"digest-3": "label-3"}))
                )
        migration.migrate(self.folder)
        state = self._releases()
        (((identity, _slot), _entries),) = [item for item in state["index"].items() if item[0][1] == "named"]
        self.assertEqual(state["keys"], {identity: b"k" * 32})
        self.assertEqual(state["index"][(identity, "sheets")], {"digest-1": "label-1"})
        self.assertEqual((self.project / ".spsheet-project-id").read_text(encoding="ascii").strip(), identity)

    def test_conflicting_legacy_keys_stop_without_changes(self):
        legacy2 = self._second_spelling()
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO project_keys VALUES(?,?)", (legacy2, b"x" * 32))
        before = self._releases()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self._releases(), before)
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(self.path))

    def test_collided_new_key_stops_then_human_removal_recovers(self):
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO project_keys VALUES(?,?)", (self.identity, b"x" * 32))
                db.execute(
                    "INSERT INTO name_index VALUES(?,?,?)",
                    (self.identity, "sheets", json.dumps({"digest-9": "label-9"})),
                )
        before = self._releases()
        with self.assertRaisesRegex(ValueError, "衝突"):
            migration.migrate(self.folder)
        self.assertEqual(self._releases(), before)
        # The person keeps the legacy key side and re-runs the migration.
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("DELETE FROM project_keys WHERE project=?", (self.identity,))
                db.execute("DELETE FROM name_index WHERE project=?", (self.identity,))
        migration.migrate(self.folder)
        state = self._releases()
        self.assertEqual(state["keys"], {self.identity: b"k" * 32})
        self.assertEqual(state["index"], {(self.identity, "sheets"): {"digest-1": "label-1"}})

    def test_failure_after_apply_removes_created_marker(self):
        (self.project / ".spsheet-project-id").unlink()
        with patch.object(migration, "_ensure_pre_send_table", side_effect=RuntimeError("synthetic")):
            with self.assertRaises(RuntimeError):
                migration.migrate(self.folder)
        self.assertFalse((self.project / ".spsheet-project-id").exists())
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(self.path))
        self.assertEqual(self._releases()["keys"], {self.legacy: b"k" * 32})

    def test_releases_commit_failure_is_partial_and_rerun_completes(self):
        real_connect = sqlite3.connect
        fired = []

        class FailReleasesCommit(sqlite3.Connection):
            def commit(self):
                if not fired:
                    fired.append(True)
                    raise sqlite3.OperationalError("synthetic releases commit failure")
                return super().commit()

        def flaky_connect(*args, **kwargs):
            uri = str(args[0]) if args else ""
            if "releases.sqlite" in uri and "mode=rw" in uri:
                kwargs["factory"] = FailReleasesCommit
            return real_connect(*args, **kwargs)

        with patch.object(sqlite3, "connect", flaky_connect):
            with self.assertRaises(migration.PartialMigrationError) as failure:
                migration.migrate(self.folder)
        self.assertIn("再実行", str(failure.exception))
        # The history DB is migrated; the registry still holds the legacy row.
        self.assertEqual(_settings(self.path)[migration.MIGRATED_MARKER], 1)
        self.assertEqual(self._releases()["keys"], {self.legacy: b"k" * 32})
        migration.migrate(self.folder)
        state = self._releases()
        self.assertEqual(state["keys"], {self.identity: b"k" * 32})
        self.assertEqual(state["index"], {(self.identity, "sheets"): {"digest-1": "label-1"}})


class CellReleaseMigrationTest(unittest.TestCase):
    """Old absolute-path cell receipts move to (project ID, shared/<name>)."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        self.releases = self.folder / "releases.sqlite"
        _legacy_v7(self.path)
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proj"
        (self.project / "shared").mkdir(parents=True)
        self.identity = "project-" + "ab" * 16
        (self.project / ".spsheet-project-id").write_text(self.identity + "\n", encoding="ascii")
        self.shared = self.project / "shared" / "selected.json"
        self.shared.write_bytes(b'{"synthetic": true}\n')
        self.digest = hashlib.sha256(self.shared.read_bytes()).hexdigest()
        self.legacy = os.path.normcase(str(self.shared.absolute()))
        self.pending = os.path.normcase(str((self.project / "shared" / "inflight.json").absolute()))
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.executescript("""
                    CREATE TABLE releases (path TEXT PRIMARY KEY, book TEXT, digest TEXT);
                    CREATE TABLE pending_cells (path TEXT PRIMARY KEY);
                """)
                db.execute("INSERT INTO releases VALUES (?,?,?)", (self.legacy, BOOK, self.digest))
                db.execute("INSERT INTO pending_cells VALUES (?)", (self.pending,))

    def _rows(self):
        with closing(sqlite3.connect(self.releases)) as db:
            return (
                sorted(db.execute("SELECT * FROM releases").fetchall()),
                sorted(db.execute("SELECT * FROM pending_cells").fetchall()),
            )

    def test_old_cell_rows_rekeyed_and_rerun_is_noop(self):
        migration.migrate(self.folder)
        expected = (
            [(self.identity, "shared/selected.json", BOOK, self.digest)],
            [(self.identity, "shared/inflight.json")],
        )
        self.assertEqual(self._rows(), expected)
        migration.migrate(self.folder)
        self.assertEqual(self._rows(), expected)

    def test_missing_project_folder_stops_without_changes(self):
        gone = os.path.normcase(str((self.folder / "gone" / "shared" / "x.json").absolute()))
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO releases VALUES (?,?,?)", (gone, BOOK, "a" * 64))
        before_history, before_releases = self.path.read_bytes(), self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before_history)
        self.assertEqual(self.releases.read_bytes(), before_releases)

    def test_conflicting_rekey_stops_without_changes(self):
        clone = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proj-clone"
        (clone / "shared").mkdir(parents=True)
        (clone / ".spsheet-project-id").write_text(self.identity + "\n", encoding="ascii")
        clash = os.path.normcase(str((clone / "shared" / "selected.json").absolute()))
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO releases VALUES (?,?,?)", (clash, BOOK, "b" * 64))
        before = self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.releases.read_bytes(), before)


class GasPlacementMigrationTest(unittest.TestCase):
    """The old absolute-path GAS placement moves to the marker-ID placement."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.folder / "history.sqlite"
        self.releases = self.folder / "releases.sqlite"
        _legacy_v7(self.path)
        self.project = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proj"
        self.project.mkdir()
        self.identity = "project-" + "ab" * 16
        (self.project / ".spsheet-project-id").write_text(self.identity + "\n", encoding="ascii")
        self.old_id = "project-" + "cd" * 16
        self.old_root = self.folder / "sources" / self.old_id
        self.new_root = self.folder / "sources" / self.identity
        self.drop = self.old_root / "bound-folder"
        (self.drop / "gas").mkdir(parents=True)
        (self.drop / "gas" / "Code.gs").write_text("synthetic original\n", encoding="utf-8")
        (self.drop / "spreadsheet.json").write_text(
            json.dumps({"spreadsheet_id": BOOK, "title": "synthetic"}), encoding="utf-8"
        )
        candidate = self.old_root / "candidates" / ("c" * 32)
        (candidate).mkdir(parents=True)
        (candidate / "Code.gs").write_text("synthetic candidate\n", encoding="utf-8")
        (candidate / "manifest.json").write_text("{}\n", encoding="utf-8")
        self.label = "label-1"
        self.release_id = "rel-" + "f" * 32
        self.shared_path = os.path.normcase(str(self.project / "sources" / self.label / "releases" / self.release_id))
        self.source_id = "source-" + "e" * 32
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.executescript("""
                    CREATE TABLE gas_projects (path TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL);
                    CREATE TABLE gas_sources (project TEXT, book TEXT, path TEXT UNIQUE NOT NULL,
                        id TEXT UNIQUE NOT NULL, PRIMARY KEY(project,book));
                    CREATE TABLE gas_releases (path TEXT PRIMARY KEY, digest TEXT);
                    CREATE TABLE gas_originals (path TEXT PRIMARY KEY, files TEXT);
                    CREATE TABLE gas_release_generations (project TEXT NOT NULL, label TEXT NOT NULL,
                        release_id TEXT NOT NULL, path TEXT NOT NULL, digest TEXT NOT NULL,
                        state TEXT NOT NULL, PRIMARY KEY(project,label,release_id));
                    CREATE TABLE gas_active_releases (project TEXT NOT NULL, label TEXT NOT NULL,
                        release_id TEXT NOT NULL, PRIMARY KEY(project,label));
                    CREATE TABLE project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL);
                """)
                db.execute(
                    "INSERT INTO gas_projects VALUES(?,?)",
                    (os.path.normcase(str(self.project.absolute())), self.old_id),
                )
                db.execute(
                    "INSERT INTO gas_sources VALUES(?,?,?,?)",
                    (self.old_id, BOOK, os.path.normcase(str(self.drop.absolute())), self.source_id),
                )
                db.execute(
                    "INSERT INTO gas_release_generations VALUES(?,?,?,?,?,?)",
                    (self.old_id, self.label, self.release_id, self.shared_path, "a" * 64, "PUBLISHED"),
                )
                db.execute("INSERT INTO gas_active_releases VALUES(?,?,?)", (self.old_id, self.label, self.release_id))
                db.execute("INSERT INTO gas_releases VALUES(?,?)", (self.shared_path, "a" * 64))
                db.execute(
                    "INSERT INTO gas_originals VALUES(?,?)",
                    (self.shared_path, json.dumps({"files": {"Code.gs": "b" * 64}, "revealed_books": []})),
                )
                db.execute("INSERT INTO project_keys VALUES(?,?)", (self.identity, b"k" * 32))
        _attempt(self.path, "att-gas-place", "APPLIED", "applied")
        _sql(
            self.path,
            "INSERT INTO publication_intents VALUES(?,?,?,?,?,?,?,?)",
            "att-gas-place",
            self.old_id,
            "proj",
            "gas",
            f"sources/{self.label}/releases/{self.release_id}",
            "a" * 64,
            "{}",
            "CONFIRMED",
        )

    def _state(self):
        with closing(sqlite3.connect(self.releases)) as db:
            names = {n for (n,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            state = {"tables": names}
            for name in (
                "gas_sources",
                "gas_releases",
                "gas_originals",
                "gas_release_generations",
                "gas_active_releases",
            ):
                if name in names:
                    state[name] = sorted(db.execute(f"SELECT * FROM {name}").fetchall())
            return state

    def _history_project_id(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT project_id FROM publication_intents").fetchone()[0]

    def test_multiple_generations_keep_one_active_release(self):
        previous = "rel-" + "d" * 32
        _sql(
            self.releases,
            "INSERT INTO gas_release_generations VALUES(?,?,?,?,?,?)",
            self.old_id,
            self.label,
            previous,
            self.shared_path.replace(self.release_id, previous),
            "b" * 64,
            "PUBLISHED",
        )
        migration.migrate(self.folder)
        state = self._state()
        self.assertEqual(
            [row[:3] for row in state["gas_release_generations"]],
            [(self.identity, self.label, rid) for rid in (previous, self.release_id)],
        )
        self.assertEqual(state["gas_active_releases"], [(self.identity, self.label, self.release_id)])

    def test_a_share_already_recorded_under_the_project_id_does_not_stop_the_migration(self):
        other = "project-" + "ef" * 16
        row = (other, "other", "header", "shared/header.json", "c" * 64, "{}", "CONFIRMED")
        _attempt(self.path, "att-header", "APPLIED", "published")
        _sql(self.path, "INSERT INTO publication_intents VALUES(?,?,?,?,?,?,?,?)", "att-header", *row)
        migration.migrate(self.folder)
        with closing(sqlite3.connect(self.path)) as db:
            found = {project for (project,) in db.execute("SELECT project_id FROM publication_intents")}
        self.assertEqual(found, {self.identity, other})

    def test_old_placement_moves_and_records_are_rekeyed(self):
        migration.migrate(self.folder)
        self.assertFalse(self.old_root.exists())
        moved_drop = self.new_root / "bound-folder"
        self.assertEqual((moved_drop / "gas" / "Code.gs").read_text(encoding="utf-8"), "synthetic original\n")
        self.assertEqual(
            (self.new_root / "candidates" / ("c" * 32) / "Code.gs").read_text(encoding="utf-8"), "synthetic candidate\n"
        )
        state = self._state()
        self.assertNotIn("gas_projects", state["tables"])
        ((project, book, path, source_id),) = state["gas_sources"]
        self.assertEqual((project, book, source_id), (self.identity, BOOK, self.source_id))
        # Same spelling as gas_source_id looks up, not only the same Path.
        self.assertEqual(path, os.path.normcase(str((self.new_root / "bound-folder").resolve())))
        ((project, label, release_id, path, _digest, _state_name),) = state["gas_release_generations"]
        self.assertEqual((project, label, release_id), (self.identity, self.label, self.release_id))
        self.assertEqual(path, f"sources/{self.label}/releases/{self.release_id}")
        self.assertEqual(state["gas_active_releases"], [(self.identity, self.label, self.release_id)])
        self.assertEqual(state["gas_releases"], [(self.release_id, "a" * 64)])
        self.assertEqual(state["gas_originals"][0][0], self.release_id)
        self.assertEqual(self._history_project_id(), self.identity)
        # Re-running changes nothing.
        migration.migrate(self.folder)
        self.assertEqual(self._state(), state)
        self.assertEqual(self._history_project_id(), self.identity)
        self.assertTrue(moved_drop.is_dir())

    def test_interrupted_move_resumes_on_rerun(self):
        # The folder rename already happened; both DB transactions rolled back.
        self.old_root.rename(self.new_root)
        migration.migrate(self.folder)
        self.assertEqual(self._history_project_id(), self.identity)
        state = self._state()
        self.assertEqual(state["gas_sources"][0][0], self.identity)
        self.assertEqual(
            (self.new_root / "bound-folder" / "gas" / "Code.gs").read_text(encoding="utf-8"), "synthetic original\n"
        )

    def test_failed_second_move_renames_the_first_back(self):
        other = Path(self.enterContext(tempfile.TemporaryDirectory())) / "proj2"
        other.mkdir()
        identity2 = "project-" + "12" * 16
        (other / ".spsheet-project-id").write_text(identity2 + "\n", encoding="ascii")
        old_id2 = "project-" + "34" * 16
        old_root2 = self.folder / "sources" / old_id2
        old_root2.mkdir(parents=True)
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute("INSERT INTO gas_projects VALUES(?,?)", (os.path.normcase(str(other.absolute())), old_id2))
        real_rename = Path.rename

        def failing_rename(path, target):
            if Path(path) == old_root2:
                raise OSError("synthetic move failure")
            return real_rename(path, target)

        with patch.object(Path, "rename", failing_rename):
            with self.assertRaises(OSError):
                migration.migrate(self.folder)
        self.assertTrue(self.old_root.is_dir())
        self.assertFalse(self.new_root.exists())
        self.assertTrue(old_root2.is_dir())
        self.assertIn(self.old_id, {row[0] for row in self._state()["gas_sources"]})
        self.assertEqual(self._history_project_id(), self.old_id)

    def test_history_commit_failure_after_moves_reruns_to_completion(self):
        (self.project / ".spsheet-project-id").unlink()
        real_connect = sqlite3.connect
        fired = []

        class FailHistoryCommit(sqlite3.Connection):
            def commit(self):
                if not fired:
                    fired.append(True)
                    raise sqlite3.OperationalError("synthetic history commit failure")
                return super().commit()

        def flaky_connect(*args, **kwargs):
            uri = str(args[0]) if args else ""
            if "history.sqlite" in uri and "mode=rw" in uri:
                kwargs["factory"] = FailHistoryCommit
            return real_connect(*args, **kwargs)

        with patch.object(sqlite3, "connect", flaky_connect):
            with self.assertRaises(sqlite3.OperationalError):
                migration.migrate(self.folder)
        self.assertNotIn(migration.MIGRATED_MARKER, _settings(self.path))
        self.assertEqual(self._history_project_id(), self.old_id)
        # The folders already moved under the marker this run created; the
        # marker stays so the re-run resumes under the same identity.
        identity = (self.project / ".spsheet-project-id").read_text(encoding="ascii").strip()
        self.assertTrue((self.folder / "sources" / identity / "bound-folder").is_dir())
        self.assertFalse(self.old_root.exists())
        migration.migrate(self.folder)
        self.assertEqual(self._history_project_id(), identity)
        state = self._state()
        self.assertEqual(state["gas_sources"][0][0], identity)
        self.assertEqual(
            (self.folder / "sources" / identity / "bound-folder" / "gas" / "Code.gs").read_text(encoding="utf-8"),
            "synthetic original\n",
        )

    def test_old_placement_spreadsheet_mismatch_stops_without_changes(self):
        # The bound folder still sits under the old placement root, so the
        # spreadsheet.json mismatch check must find it there (a rooted
        # remainder path must not discard the placement root).
        (self.drop / "spreadsheet.json").write_text(
            json.dumps({"spreadsheet_id": "differentBookForMigrationTest000000002", "title": "synthetic"}),
            encoding="utf-8",
        )
        before = self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.releases.read_bytes(), before)
        self.assertTrue(self.old_root.is_dir())
        self.assertFalse(self.new_root.exists())

    def test_destination_collision_stops_without_changes(self):
        self.new_root.mkdir(parents=True)
        before_history, before_releases = self.path.read_bytes(), self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.path.read_bytes(), before_history)
        self.assertEqual(self.releases.read_bytes(), before_releases)
        self.assertTrue((self.drop / "gas" / "Code.gs").is_file())
        self.assertEqual(list(self.new_root.iterdir()), [])

    def test_link_in_drop_folder_stops_without_changes(self):
        target = self.folder / "linked-target.gs"
        target.write_text("synthetic\n", encoding="utf-8")
        try:
            (self.drop / "gas" / "linked.gs").symlink_to(target)
        except OSError:
            self.skipTest("file symlinks unavailable")
        before = self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.releases.read_bytes(), before)
        self.assertTrue(self.old_root.is_dir())
        self.assertFalse(self.new_root.exists())

    def test_hardlink_in_drop_folder_stops_without_changes(self):
        target = self.folder / "hardlinked-target.gs"
        try:
            os.link(target, self.drop / "gas" / "linked.gs")
        except OSError:
            target.write_text("synthetic\n", encoding="utf-8")
            try:
                os.link(target, self.drop / "gas" / "linked.gs")
            except OSError:
                self.skipTest("hard links unavailable")
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertTrue(self.old_root.is_dir())
        self.assertFalse(self.new_root.exists())

    def test_record_outside_drop_folder_stops_without_changes(self):
        with closing(sqlite3.connect(self.releases)) as db:
            with db:
                db.execute(
                    "UPDATE gas_sources SET path=? WHERE project=?",
                    (str(self.folder / "elsewhere" / "bound-folder"), self.old_id),
                )
        before = self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.releases.read_bytes(), before)
        self.assertTrue(self.old_root.is_dir())
        self.assertFalse(self.new_root.exists())

    def test_missing_drop_folder_for_a_record_stops_without_changes(self):
        # The sources row from setUp has no folder at either placement.
        shutil.rmtree(self.old_root)
        before = self.releases.read_bytes()
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertEqual(self.releases.read_bytes(), before)
        self.assertFalse(self.new_root.exists())

    def test_duplicate_bound_folder_stops_without_changes(self):
        other = self.old_root / "another-folder"
        (other / "gas").mkdir(parents=True)
        (other / "spreadsheet.json").write_text(
            json.dumps({"spreadsheet_id": BOOK, "title": "synthetic"}), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            migration.migrate(self.folder)
        self.assertTrue(self.old_root.is_dir())
        self.assertFalse(self.new_root.exists())


if __name__ == "__main__":
    unittest.main()
