import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_core import access, management_reads, outcome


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

    def undo_payload(self, cells=None, digest="a" * 64):
        return json.dumps(
            {
                "v": 1,
                "cells": [[0, 0, 0, {"stringValue": "old"}]] if cells is None else cells,
                "applied_digest": digest,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def test_unsupported_history_is_rejected_without_changes(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(
                "CREATE TABLE reservations (digest TEXT PRIMARY KEY);INSERT INTO reservations VALUES('partial');"
            )
            for version in (*range(8), 9):
                with self.subTest(version=version):
                    db.execute(f"PRAGMA user_version={version}")
                    before = self.path.read_bytes()
                    with self.assertRaises(sqlite3.DatabaseError):
                        self.store()
                    with self.assertRaises(access.UnsupportedHistory), access.read_history(None):
                        self.fail("unsupported history opened for reading")
                    self.assertEqual(self.path.read_bytes(), before)

    def test_pre_send_values_round_trip_caps_and_expiry(self):
        import time as _time

        store = self.store()
        attempt = store.create_attempt("book", "sheets_write", state="UNKNOWN")
        payload = '{"v":1,"cells":[[0,0,0,{"stringValue":"old"}]]}'
        self.assertTrue(store.record_pre_send_values(attempt, "book", payload))
        self.assertEqual(store.pre_send_values(attempt), {"v": 1, "cells": [[0, 0, 0, {"stringValue": "old"}]]})
        # Oversized payloads store nothing.
        other = store.create_attempt("book", "sheets_write", state="UNKNOWN")
        self.assertFalse(store.record_pre_send_values(other, "book", "x" * (access.PRE_SEND_MAX_BYTES + 1)))
        self.assertIsNone(store.pre_send_values(other))
        # Expired rows read as absent and are purged by the next record.
        stale = store.create_attempt("book", "sheets_write", state="UNKNOWN")
        self.assertTrue(
            store.record_pre_send_values(
                stale, "book", payload, captured=int(_time.time()) - access.PRE_SEND_RETENTION_SECONDS - 1
            )
        )
        self.assertIsNone(store.pre_send_values(stale))
        fresh = store.create_attempt("book", "sheets_write", state="DISPATCHING")
        self.assertTrue(store.record_pre_send_values(fresh, "book", payload))
        self.assertIsNone(
            store.db.execute("SELECT 1 FROM write_attempt_pre_values WHERE attempt_id=?", (stale,)).fetchone()
        )
        # Unknown attempts are rejected by the foreign key (the send path
        # catches this and proceeds without evidence).
        with self.assertRaises(sqlite3.IntegrityError):
            store.record_pre_send_values("att-missing", "book", payload)
        self.assertTrue(store.delete_pre_send_values(attempt))
        self.assertIsNone(store.pre_send_values(attempt))

    def test_expired_and_settled_pre_send_values_are_purged_on_open(self):
        store = self.store()
        payload = '{"v":1,"cells":[[0,0,0,{"stringValue":"old"}]]}'
        now = int(time.time())
        fresh = store.create_attempt("book", "sheets_write", state="UNKNOWN")
        expired = store.create_attempt("book", "sheets_write", state="UNKNOWN")
        settled = store.create_attempt("book", "sheets_write", state="APPLIED")
        # Inserted directly: recording through the API would purge first.
        with store.db:
            store.db.executemany(
                "INSERT INTO write_attempt_pre_values VALUES(?,?,?,?)",
                [
                    (fresh, "book", now, payload),
                    (expired, "book", now - access.PRE_SEND_RETENTION_SECONDS - 1, payload),
                    (settled, "book", now, payload),
                ],
            )
        present = {row[0] for row in store.db.execute("SELECT attempt_id FROM write_attempt_pre_values")}
        self.assertEqual(present, {fresh, expired, settled})
        store.db.close()

        reopened = self.store()
        present = {row[0] for row in reopened.db.execute("SELECT attempt_id FROM write_attempt_pre_values")}
        self.assertEqual(present, {fresh})
        # An expired row that reaches a read is deleted on sight.
        stale = reopened.create_attempt("book", "sheets_write", state="UNKNOWN")
        self.assertTrue(
            reopened.record_pre_send_values(
                stale, "book", payload, captured=int(time.time()) - access.PRE_SEND_RETENTION_SECONDS - 1
            )
        )
        self.assertIsNone(reopened.pre_send_values(stale))
        self.assertIsNone(
            reopened.db.execute("SELECT 1 FROM write_attempt_pre_values WHERE attempt_id=?", (stale,)).fetchone()
        )
        self.assertIsNotNone(reopened.pre_send_values(fresh))

    def test_undo_snapshot_round_trip_applied_only_book_and_delete(self):
        store = self.store()
        cells = [[0, 0, 0, {"stringValue": "old"}], [0, 1, 2, {"formulaValue": "=A1", "note": "合成メモ"}]]
        payload = self.undo_payload(cells, digest="b" * 64)
        attempt = store.create_attempt("book", "sheets_write", state="UNKNOWN")
        self.assertTrue(store.record_undo_snapshot(attempt, "book", payload))
        # Recording is allowed before the outcome settles, but reading the
        # values back is limited to APPLIED attempts.
        self.assertIsNone(store.undo_snapshot(attempt))
        self.assertIsNotNone(
            store.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt,)).fetchone()
        )
        self.assertTrue(store.transition_attempt(attempt, "UNKNOWN", "APPLIED", effect="applied"))
        self.assertEqual(store.undo_snapshot(attempt), {"v": 1, "cells": cells, "applied_digest": "b" * 64})
        # A rejected (not-applied) attempt never reads back either.
        rejected = store.create_attempt("book", "sheets_write", state="REJECTED_NOT_APPLIED")
        self.assertTrue(store.record_undo_snapshot(rejected, "book", payload))
        self.assertIsNone(store.undo_snapshot(rejected))
        # The recorded book must match the attempt's book.
        other = store.create_attempt("other-book", "sheets_write", state="APPLIED")
        self.assertFalse(store.record_undo_snapshot(other, "book", payload))
        self.assertIsNone(
            store.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (other,)).fetchone()
        )
        # Unknown attempts fail through the foreign key, like pre-send values.
        with self.assertRaises(sqlite3.IntegrityError):
            store.record_undo_snapshot("att-missing", "book", payload)
        # Manual deletion: True once, then the row is gone for good.
        self.assertTrue(store.delete_undo_snapshot(attempt))
        self.assertIsNone(store.undo_snapshot(attempt))
        self.assertFalse(store.delete_undo_snapshot(attempt))
        self.assertFalse(store.delete_undo_snapshot(""))
        # Malformed shapes store nothing.
        for bad in (
            self.undo_payload(digest="not-a-digest"),
            self.undo_payload(cells=[]),
            self.undo_payload(cells=[[0, 0, 0, {"effectiveValue": {"stringValue": "x"}}]]),
            self.undo_payload(cells=[[0, 0, 0, {}], [0, 0, 0, {}]]),
            self.undo_payload(cells=[[-1, 0, 0, {}]]),
            self.undo_payload(cells=[[0, 0, 0, {"numberValue": float("inf")}]]),
            '{"v":1,"cells":[[0,0,0,{}]],"applied_digest":"' + "a" * 64 + '","extra":1}',
            "not json",
        ):
            with self.subTest(bad=bad[:40]):
                self.assertFalse(store.record_undo_snapshot(other, "other-book", bad))
        self.assertIsNone(
            store.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (other,)).fetchone()
        )

    def test_undo_snapshot_cell_and_byte_boundaries(self):
        store = self.store()
        attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
        at_cap = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(
            store.record_undo_snapshot(
                at_cap, "book", self.undo_payload([[0, i, 0, {}] for i in range(access.UNDO_MAX_CELLS)])
            )
        )
        over_cells = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertFalse(
            store.record_undo_snapshot(
                over_cells, "book", self.undo_payload([[0, i, 0, {}] for i in range(access.UNDO_MAX_CELLS + 1)])
            )
        )
        base = self.undo_payload([[0, 0, 0, {"stringValue": ""}]])
        padding = access.UNDO_MAX_BYTES - len(base.encode("utf-8"))
        exact = self.undo_payload([[0, 0, 0, {"stringValue": "a" * padding}]])
        self.assertEqual(len(exact.encode("utf-8")), access.UNDO_MAX_BYTES)
        self.assertTrue(store.record_undo_snapshot(attempt, "book", exact))
        self.assertEqual(
            store.db.execute(
                "SELECT size,cell_count FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt,)
            ).fetchone(),
            (access.UNDO_MAX_BYTES, 1),
        )
        over_bytes = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertFalse(
            store.record_undo_snapshot(
                over_bytes, "book", self.undo_payload([[0, 0, 0, {"stringValue": "a" * (padding + 1)}]])
            )
        )
        # The cap counts UTF-8 bytes, not characters.
        multibyte = self.undo_payload([[0, 0, 0, {"stringValue": "あ" * 400_000}]])
        self.assertLess(len(multibyte), access.UNDO_MAX_BYTES)
        self.assertGreater(len(multibyte.encode("utf-8")), access.UNDO_MAX_BYTES)
        self.assertFalse(store.record_undo_snapshot(over_bytes, "book", multibyte))
        self.assertIsNone(
            store.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (over_bytes,)).fetchone()
        )

    def test_undo_snapshot_expiry_on_reference_record_and_open(self):
        store = self.store()
        now = int(time.time())
        payload = self.undo_payload()
        expired = store.create_attempt("book", "sheets_write", state="APPLIED")
        fresh = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(
            store.record_undo_snapshot(expired, "book", payload, captured=now - access.UNDO_RETENTION_SECONDS - 5)
        )
        self.assertTrue(
            store.record_undo_snapshot(fresh, "book", payload, captured=now - access.UNDO_RETENTION_SECONDS + 3600)
        )
        # Each record purges against its own captured time, so the expired
        # row is still there; a reference never returns it and never writes.
        changes = store.db.total_changes
        self.assertIsNone(store.undo_snapshot(expired))
        self.assertFalse(store.has_undo_snapshot(expired))
        self.assertEqual(store.db.total_changes, changes)
        self.assertIsNotNone(store.undo_snapshot(fresh))
        # A directly inserted expired row is purged by the next record...
        stale = store.create_attempt("book", "sheets_write", state="APPLIED")
        with store.db:
            store.db.execute(
                "INSERT INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
                (stale, "book", now - access.UNDO_RETENTION_SECONDS - 5, payload, len(payload.encode("utf-8")), 1),
            )
        another = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(store.record_undo_snapshot(another, "book", payload))
        self.assertIsNone(
            store.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (stale,)).fetchone()
        )
        store.db.close()
        # ...and by reopening the database.
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                db.execute(
                    "INSERT INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
                    (stale, "book", now - access.UNDO_RETENTION_SECONDS - 5, payload, len(payload.encode("utf-8")), 1),
                )
        reopened = self.store()
        self.assertIsNone(
            reopened.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (stale,)).fetchone()
        )
        self.assertIsNotNone(reopened.undo_snapshot(another))

    def test_undo_reference_does_not_wait_for_another_writer(self):
        store = self.store()
        attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(store.record_undo_snapshot(attempt, "book", self.undo_payload()))
        other = self.store()
        store.db.execute("PRAGMA busy_timeout=0")  # Any write attempt fails at once.
        with other.policy_write():
            self.assertIsNotNone(store.undo_snapshot(attempt))
            self.assertIsNone(store.undo_snapshot("att-missing"))
            self.assertTrue(store.has_undo_snapshot(attempt))

    def test_undo_snapshot_total_cap_evicts_oldest_first(self):
        store = self.store()
        base = self.undo_payload([[0, 0, 0, {"stringValue": ""}]])
        padding = access.UNDO_MAX_BYTES - len(base.encode("utf-8"))
        payload = self.undo_payload([[0, 0, 0, {"stringValue": "a" * padding}]])
        self.assertEqual(len(payload.encode("utf-8")), access.UNDO_MAX_BYTES)
        now = int(time.time())
        count = access.UNDO_TOTAL_MAX_BYTES // access.UNDO_MAX_BYTES + 1
        attempts = []
        for index in range(count):
            attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
            self.assertTrue(store.record_undo_snapshot(attempt, "book", payload, captured=now - 1000 + index))
            attempts.append(attempt)
        present = [
            row[0]
            for row in store.db.execute("SELECT attempt_id FROM write_attempt_undo_snapshots ORDER BY captured ASC")
        ]
        self.assertEqual(present, attempts[1:])  # Only the oldest was evicted.
        (total,) = store.db.execute("SELECT COALESCE(SUM(size),0) FROM write_attempt_undo_snapshots").fetchone()
        self.assertLessEqual(total, access.UNDO_TOTAL_MAX_BYTES)
        self.assertIsNone(store.undo_snapshot(attempts[0]))
        self.assertIsNotNone(store.undo_snapshot(attempts[-1]))

    def test_undo_snapshot_survives_reconnect_and_missing_table_is_recreated(self):
        store = self.store()
        attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(store.record_undo_snapshot(attempt, "book", self.undo_payload()))
        store.db.close()
        reopened = self.store()
        self.assertIsNotNone(reopened.undo_snapshot(attempt))
        self.assertEqual(reopened.db.execute("PRAGMA user_version").fetchone(), (8,))
        reopened.db.close()
        # An existing v8 file without the auxiliary table gains it on open.
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TABLE write_attempt_undo_snapshots")
        recreated = self.store()
        self.assertEqual(recreated.db.execute("PRAGMA user_version").fetchone(), (8,))
        self.assertEqual(recreated.db.execute("SELECT count(*) FROM write_attempt_undo_snapshots").fetchone(), (0,))
        self.assertIsNone(recreated.undo_snapshot(attempt))
        self.assertTrue(recreated.record_undo_snapshot(attempt, "book", self.undo_payload()))
        self.assertIsNotNone(recreated.undo_snapshot(attempt))

    def test_undo_snapshot_rollback_savepoint_and_caller_transaction(self):
        store = self.store()
        attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
        payload = self.undo_payload()
        # A rolled-back caller transaction leaves no row behind...
        with self.assertRaises(RuntimeError):
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                self.assertTrue(store.record_undo_snapshot(attempt, "book", payload))
                raise RuntimeError("synthetic")
        self.assertIsNone(store.undo_snapshot(attempt))
        self.assertEqual(store.db.execute("SELECT count(*) FROM write_attempt_undo_snapshots").fetchone(), (0,))
        # ...and a committed one persists without the API committing early.
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            self.assertTrue(store.record_undo_snapshot(attempt, "book", payload))
            self.assertIsNotNone(store.undo_snapshot(attempt))
            self.assertTrue(store.db.in_transaction)
        self.assertIsNotNone(store.undo_snapshot(attempt))
        # Deleting inside a rolled-back transaction restores the row.
        with self.assertRaises(RuntimeError):
            with store.db:
                store.db.execute("BEGIN IMMEDIATE")
                self.assertTrue(store.delete_undo_snapshot(attempt))
                raise RuntimeError("synthetic")
        self.assertIsNotNone(store.undo_snapshot(attempt))
        # The savepoint pattern the send path uses: a failed insert (missing
        # attempt) rolls back to the savepoint and the outer transaction,
        # including a following valid record, still commits.
        with store.db:
            store.db.execute("BEGIN IMMEDIATE")
            store.db.execute("SAVEPOINT undo_snapshot")
            with self.assertRaises(sqlite3.IntegrityError):
                store.record_undo_snapshot("att-missing", "book", payload)
            store.db.execute("ROLLBACK TO undo_snapshot")
            store.db.execute("RELEASE undo_snapshot")
            self.assertTrue(store.record_undo_snapshot(attempt, "book", payload))
        self.assertIsNotNone(store.undo_snapshot(attempt))

    def test_undo_snapshot_expires_exactly_at_seven_days(self):
        store = self.store()
        payload = self.undo_payload()
        retention = access.UNDO_RETENTION_SECONDS
        captured = 1_700_000_000

        def insert(attempt, at):
            with store.db:
                store.db.execute(
                    "INSERT INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
                    (attempt, "book", at, payload, len(payload.encode("utf-8")), 1),
                )

        def present(attempt):
            return store.db.execute(
                "SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt,)
            ).fetchone()

        # One second before the seventh day: still returned and kept.
        before = store.create_attempt("book", "sheets_write", state="APPLIED")
        insert(before, captured)
        with patch.object(access.time, "time", return_value=captured + retention - 1):
            self.assertIsNotNone(store.undo_snapshot(before))
        self.assertIsNotNone(present(before))
        # Exactly at seven days and later: expired and never returned.
        for offset in (retention, retention + 1):
            with patch.object(access.time, "time", return_value=captured + offset):
                self.assertIsNone(store.undo_snapshot(before))
                self.assertFalse(store.has_undo_snapshot(before))
        # Recording purges with the same boundary: kept one second before,
        # purged at exactly seven days.
        retained = store.create_attempt("book", "sheets_write", state="APPLIED")
        insert(retained, captured)
        keeper = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(store.record_undo_snapshot(keeper, "book", payload, captured=captured + retention - 1))
        self.assertIsNotNone(present(retained))
        at_boundary = store.create_attempt("book", "sheets_write", state="APPLIED")
        self.assertTrue(store.record_undo_snapshot(at_boundary, "book", payload, captured=captured + retention))
        self.assertIsNone(present(retained))

    def test_undo_snapshot_reference_never_returns_expired_even_if_undeletable(self):
        store = self.store()
        payload = self.undo_payload()
        retention = access.UNDO_RETENTION_SECONDS
        captured = 1_700_000_000
        attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
        with store.db:
            store.db.execute(
                "INSERT INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
                (attempt, "book", captured, payload, len(payload.encode("utf-8")), 1),
            )
            store.db.execute(
                "CREATE TRIGGER fail_undo_delete BEFORE DELETE "
                "ON write_attempt_undo_snapshots "
                "BEGIN SELECT RAISE(ABORT, 'synthetic delete failure'); END"
            )
        with patch.object(access.time, "time", return_value=captured + retention + 1):
            self.assertIsNone(store.undo_snapshot(attempt))

    def test_undo_snapshot_rejects_multiple_value_types_but_allows_note(self):
        store = self.store()
        values = (
            {"stringValue": "old"},
            {"numberValue": 1},
            {"boolValue": True},
            {"formulaValue": "=A1"},
        )
        mixed = []
        for index, left in enumerate(values):
            for right in values[index + 1 :]:
                mixed.append({**left, **right})
        mixed.append({**values[0], **values[1], **values[2], **values[3]})
        attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
        for observed in mixed:
            with self.subTest(observed=sorted(observed)):
                self.assertFalse(store.record_undo_snapshot(attempt, "book", self.undo_payload([[0, 0, 0, observed]])))
        self.assertIsNone(
            store.db.execute("SELECT 1 FROM write_attempt_undo_snapshots WHERE attempt_id=?", (attempt,)).fetchone()
        )
        # A mixed row planted directly (older code) also reads as absent.
        planted = store.create_attempt("book", "sheets_write", state="APPLIED")
        planted_payload = self.undo_payload([[0, 0, 0, mixed[0]]])
        with store.db:
            store.db.execute(
                "INSERT INTO write_attempt_undo_snapshots VALUES(?,?,?,?,?,?)",
                (planted, "book", int(time.time()), planted_payload, len(planted_payload.encode("utf-8")), 1),
            )
        self.assertIsNone(store.undo_snapshot(planted))
        # note may coexist with any single value type (and alone).
        allowed = [dict(value, note="合成メモ") for value in values] + [{"note": "合成メモ"}]
        for observed in allowed:
            with self.subTest(observed=observed):
                note_attempt = store.create_attempt("book", "sheets_write", state="APPLIED")
                self.assertTrue(
                    store.record_undo_snapshot(note_attempt, "book", self.undo_payload([[0, 0, 0, observed]]))
                )
                self.assertEqual(store.undo_snapshot(note_attempt)["cells"], [[0, 0, 0, observed]])

    def test_store_rejects_symlink_and_hardlink_without_changing_targets(self):
        target = self.folder / "external.sqlite"
        target.write_bytes(b"keep")
        try:
            self.path.symlink_to(target)
        except OSError:
            self.skipTest("file symlinks unavailable")
        with self.assertRaises(ValueError):
            self.store()
        self.assertEqual(target.read_bytes(), b"keep")
        self.path.unlink()

        try:
            os.link(target, self.path)
        except OSError:
            self.skipTest("hard links unavailable")
        with self.assertRaises(ValueError):
            self.store()
        self.assertEqual(target.read_bytes(), b"keep")

    def test_execution_refuses_linked_home_before_callback(self):
        target = self.folder / "real-home"
        target.mkdir()
        linked = self.folder / "linked-home"
        try:
            linked.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        self.home.return_value = linked
        callback = Mock()
        with redirect_stderr(io.StringIO()):
            self.assertEqual(access.run(callback).code, 1)
        callback.assert_not_called()
        self.assertEqual(list(target.iterdir()), [])

    def test_execution_refuses_linked_lock_file(self):
        target = self.folder / "external-lock"
        target.write_bytes(b"keep")
        try:
            (self.folder / "execution.lock").symlink_to(target)
        except OSError:
            self.skipTest("file symlinks unavailable")
        with self.assertRaises(ValueError):
            with access.exclusive(self.folder):
                self.fail("linked lock accepted")
        self.assertEqual(target.read_bytes(), b"keep")

    def test_schema_creation_is_atomic(self):
        def fail(store):
            store.db.execute("CREATE TABLE partial (id INTEGER)")
            raise sqlite3.DatabaseError("synthetic")

        with patch.object(access.Store, "_create_schema", fail), self.assertRaises(sqlite3.DatabaseError):
            self.store()
        self.assertEqual(self.store().db.execute("PRAGMA user_version").fetchone(), (8,))

    def test_auxiliary_tables_join_the_schema_and_existing_v7_is_kept(self):
        auxiliary = (
            "write_vetoes",
            "write_veto_labels",
            "write_veto_members",
            "retry_attempts",
            "write_attempt_pre_values",
            "write_attempt_undo_snapshots",
        )
        store = self.store()
        tables = {name for (name,) in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue(set(auxiliary) <= tables)
        store.update("book", {"structure": ("許可", 0)})
        store.reject_read("book", "gas")
        self.assertTrue(store.read_vetoed("book", "gas"))
        store.db.close()

        # A v7 file written before the auxiliary tables joined the schema:
        # reopening creates only the missing tables and keeps every row.
        with closing(sqlite3.connect(self.path)) as db:
            for name in auxiliary:
                db.execute(f"DROP TABLE {name}")
        reopened = self.store()
        self.assertEqual(reopened.mode("book", "structure"), "許可")  # Existing rows survive reopening.
        self.assertEqual(reopened.list_vetoes("book"), [])
        self.assertFalse(reopened.read_vetoed("book", "gas"))
        reopened.reject_read("book", "structure")
        self.assertTrue(reopened.read_vetoed("book", "structure"))
        [(digest, _)] = reopened.list_vetoes("book")
        self.assertTrue(reopened.restore_veto("book", digest))
        self.assertEqual(reopened.list_vetoes("book"), [])

    def test_unexpected_errors_are_logged_without_their_content(self):
        def fail(_store):
            try:
                raise KeyError("cell-canary")
            except KeyError as exc:
                raise RuntimeError("path-canary C:/secret/projects") from exc

        output = io.StringIO()
        self.assertEqual(access.run(fail, report=lambda message, **_: output.write(message)).code, 3)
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

    def test_callback_fault_is_not_reported_as_pre_execution_rejection(self):
        with outcome.request_ref.set("R-" + "0" * 32), redirect_stderr(io.StringIO()):
            observed = access.run(Mock(side_effect=RuntimeError("synthetic-private")))
        self.assertEqual(
            (observed.status, observed.effect, observed.stage, observed.code), ("unknown", "unknown", "execute", 3)
        )
        log = (self.folder / "errors.log").read_text(encoding="utf-8")
        self.assertIn("request=R-" + "0" * 32, log)
        self.assertNotIn("synthetic-private", log)

    def test_unversioned_history_blocks_callback(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE rules (book TEXT, action TEXT, mode TEXT, expires INTEGER);
                INSERT INTO rules VALUES('a','structure','許可',0);
                CREATE TRIGGER fail BEFORE UPDATE ON rules BEGIN SELECT RAISE(ABORT,'synthetic'); END;
            """)
            callback = Mock()
            with redirect_stderr(io.StringIO()):
                self.assertEqual(access.run(callback).code, 1)
            callback.assert_not_called()
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT mode FROM rules").fetchone(), ("許可",))
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='jobs'").fetchone())

    def test_an_old_history_and_a_blocked_folder_have_different_reasons(self):
        def stopped():
            callback = Mock()
            with redirect_stderr(io.StringIO()):
                result = access.run(callback)
            callback.assert_not_called()
            self.assertEqual((result.status, result.stage), ("rejected", "history"))
            return result.reason

        with patch.object(access, "exclusive", side_effect=PermissionError("synthetic")):
            self.assertEqual(stopped(), "history_access")
        self.path.mkdir()  # A directory can have multiple links on POSIX.
        self.assertEqual(stopped(), "history_access")
        self.path.rmdir()
        self.store().db.close()
        self.path.chmod(0o400)
        self.addCleanup(self.path.chmod, 0o600)
        if not os.access(self.path, os.W_OK):  # A privileged user can still write.
            self.assertEqual(stopped(), "history_access")
        self.path.chmod(0o600)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=7")
        self.assertEqual(stopped(), "history_version")

    def test_auto_disclosure_defaults_to_limited_and_keeps_existing_access(self):
        store = self.store()
        store.update("a", {"structure": ("許可", 0), "delete": ("禁止", 0)})
        store.db.close()
        store = self.store()
        self.assertEqual(store.auto_disclosure("a"), "limited")
        self.assertEqual(store.mode("a", "structure"), "許可")
        self.assertEqual(store.mode("a", "delete"), "禁止")
        self.assertEqual(store.db.execute("PRAGMA user_version").fetchone(), (8,))
        for options, expected in (
            (dict(auto_disclosure="full"), "full"),
            (dict(auto_disclosure="limited"), "limited"),
            (dict(auto_disclosure="full"), "full"),
        ):
            store.update("a", {}, **options)
            self.assertEqual(store.auto_disclosure("a"), expected)
            self.assertEqual(store.snapshot_policy("a").auto, store.auto_disclosure("a"))
        # Book title cache survives reopen.
        store.set_book_title("a", "合成の売上台帳")
        self.assertEqual(self.store().book_title("a"), "合成の売上台帳")
        with self.assertRaises(ValueError):
            store.update("a", {}, auto_disclosure="unmasked")

    def test_scope_and_pause(self):
        store = self.store()
        store.update("a", {"header": ("許可", 0), "cells": ("禁止", 0)}, headers=[(0, 1, 2, 5)], append_ids=[0, 2])
        self.assertTrue(store.allows_header(store.headers("a"), 0, 1, 2, 4))
        for bad in [("a", 0, 1, 1, 4), ("b", 0, 1, 2, 4), ("a", 0, 2, 2, 4), ("a", 1, 1, 2, 4)]:
            self.assertFalse(store.allows_header(store.headers(bad[0]), *bad[1:]))
        self.assertEqual(store.append_ids("a"), {0, 2})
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
        with subprocess.Popen(
            [sys.executable, "-I", "-c", code, str(self.folder)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                operation = Mock(return_value=0)
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(access.run(operation).code, 4)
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
            self.assertEqual(access.run(callback).code, 1)
            self.home.assert_not_called()
            callback.assert_not_called()
            self.warning.return_value = None
            self.assertEqual(access.run(callback).code, 3)
        self.assertNotIn("synthetic-private-data", err.getvalue())

    def test_reopen_preserves_scopes_and_auto_default(self):
        store = self.store()
        store.update(
            "book_full", {"structure": ("許可", 0)}, auto_disclosure="full", headers=[(0, 1, 1, 4)], append_ids=[0]
        )
        store.update("book_lim", {"delete": ("禁止", 0)})
        store.update("fallback_full", {}, auto_disclosure="full")
        store.db.close()
        store = self.store()
        self.assertEqual(store.mode("book_full", "structure"), "許可")
        self.assertEqual(store.mode("book_lim", "delete"), "禁止")
        self.assertEqual(store.auto_disclosure("book_full"), "full")
        self.assertEqual(store.auto_disclosure("fallback_full"), "full")
        self.assertEqual(store.auto_disclosure("book_lim"), "limited")
        self.assertEqual(store.headers("book_full"), {(0, 1, 1, 4)})
        self.assertEqual(store.append_ids("book_full"), {0})
        # A rules-only save never rewrites the stored auto preference.
        store.update("book_full", {"structure": ("確認", 0)})
        self.assertEqual(store.auto_disclosure("book_full"), "full")

    def test_explicit_auto_full_is_stored_and_listed(self):
        store = self.store()
        store.update("a", {"structure": ("許可", 0)})
        store.update("a", {}, auto_disclosure="full")
        self.assertEqual(store.auto_disclosure("a"), "full")
        snapshot = store.snapshot_policy("a")
        self.assertEqual((snapshot.auto, snapshot.auto_preference), ("full", "full"))
        listed = management_reads.overview(store).policies["a"]
        self.assertEqual((listed.auto, listed.auto_preference), ("full", "full"))
        store.db.close()
        reopened = self.store()
        self.assertEqual(reopened.auto_disclosure("a"), "full")
        self.assertEqual(management_reads.overview(reopened).policies["a"].auto, "full")
        # A save that does not pass auto leaves it untouched.
        reopened.update("a", {"structure": ("確認", 0)})
        self.assertEqual(reopened.auto_disclosure("a"), "full")

    def test_legacy_ceiling_table_is_refused_until_migrated(self):
        store = self.store()
        with store.db:
            store.db.execute("DELETE FROM settings WHERE name=?", (access.MIGRATED_MARKER,))
            store.db.execute("CREATE TABLE disclosures (book TEXT PRIMARY KEY, level TEXT NOT NULL)")
            store.db.execute("INSERT INTO disclosures VALUES('a','limited')")
            store.db.execute("INSERT INTO disclosure_prefs VALUES('a','full')")
        store.db.close()
        # A database still carrying the dropped ceiling table is old format;
        # refuse it and let the migration script materialize the old value.
        with self.assertRaises(access.UnsupportedHistory):
            self.store()

    def test_legacy_header_tab_name_rows_are_refused_until_migrated(self):
        store = self.store()
        with store.db:
            store.db.execute("INSERT INTO settings VALUES('header_tab_names:a',1)")
        store.db.close()
        with self.assertRaises(access.UnsupportedHistory):
            self.store()

    def test_stored_limited_auto_stays_limited_until_explicitly_changed(self):
        store = self.store()
        store.update("a", {"structure": ("許可", 0)}, auto_disclosure="full")
        self.assertEqual(store.auto_disclosure("a"), "full")
        with store.db:
            store.db.execute("INSERT OR REPLACE INTO disclosure_prefs VALUES('a','limited')")
        self.assertEqual(store.auto_disclosure("a"), "limited")
        store.update("a", {"delete": ("禁止", 0)})
        self.assertEqual(store.auto_disclosure("a"), "limited")
        self.assertEqual(management_reads.overview(store).policies["a"].auto, "limited")
        store.update("a", {}, auto_disclosure="limited")
        self.assertEqual(store.auto_disclosure("a"), "limited")

    def test_failed_save_rolls_back_explicit_auto_full(self):
        store = self.store()
        store.update("a", {"structure": ("許可", 0)})
        with self.assertRaises(ValueError):
            store.update("a", {}, auto_disclosure="full", headers=[(0, 0, 1, 2)])
        self.assertEqual(store.auto_disclosure("a"), "limited")
        self.assertIsNone(store.snapshot_policy("a").auto_preference)
        self.assertEqual(management_reads.overview(store).policies["a"].auto, "limited")

    def test_header_ranges_do_not_change_modes(self):
        store = self.store()
        store.update("a", {"header": ("禁止", 0), "structure": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        snapshot = store.snapshot_policy("a")
        self.assertEqual(snapshot.mode("header"), "禁止")
        self.assertEqual(snapshot.mode("structure"), "許可")
        expired = int(time.time()) - 1
        store.update("a", {"header": ("許可", expired)})
        self.assertEqual(store.snapshot_policy("a").mode("header"), "確認")

    def test_saved_draft_tracks_only_supplied_values_and_requires_both_revisions(self):
        store = self.store()
        base = store.snapshot_policy("a")
        draft = {"base": base, "rules": {"structure": ("許可", 0)}, "headers": {(0, 1, 1, 2)}, "append_ids": {42}}
        saved = store.apply_draft("a", draft).snapshot
        self.assertEqual((saved.book_rev, saved.header_ranges, saved.append_tabs), (1, ((0, 1, 1, 2),), (42,)))
        self.assertEqual(saved.mode("structure"), "許可")
        with self.assertRaises(ValueError):
            store.apply_draft("a", {})
        with self.assertRaises(ValueError):
            store.apply_draft("a", {"rules": {"structure": ("許可", 0)}})
        for expected in (base, saved):
            if expected is saved:
                store.set_paused(True)
            conflict = store.apply_draft("a", {"rules": {"delete": ("禁止", 0)}}, expected=expected)
            self.assertIsInstance(conflict, access.PolicyConflict)
            self.assertEqual(store.mode("a", "delete"), "確認")
        self.assertEqual(conflict.current.global_rev, saved.global_rev + 1)

    def test_typed_attempt_transition_and_unresolved_lookup(self):
        store = self.store()
        attempt = store.create_attempt(
            "synthetic-book",
            "write",
            request_ref="R-" + "1" * 32,
            proposal_ref="a" * 64,
            selected_count=2,
            unselected_count=1,
        )
        self.assertTrue(store.transition_attempt(attempt, "PREPARED", "REVIEW"))
        self.assertTrue(store.transition_attempt(attempt, "REVIEW", "DISPATCHING"))
        self.assertFalse(store.transition_attempt(attempt, "REVIEW", "APPLIED"))
        row = store.attempt(attempt)
        self.assertEqual(row[:3], (attempt, "R-" + "1" * 32, "a" * 64))
        self.assertEqual(row[6:9], ("DISPATCHING", 2, 1))
        self.assertEqual(store.attempt_history_page(status_class="unresolved")[0], row)
        self.assertTrue(store.transition_attempt(attempt, "DISPATCHING", "APPLIED", effect="applied"))
        self.assertEqual(store.attempt_history_page(status_class="unresolved"), [])
        second = store.create_attempt("synthetic-book", "read", request_ref="R-" + "2" * 32, state="UNKNOWN")
        self.assertEqual(store.find_attempt("R-" + "2" * 32)[0], second)
        self.assertEqual(store.attempt_history_page(status_class="unresolved", ref="R-" + "2" * 32)[0][0], second)

    def test_attempt_history_pages_205_unique_rows_and_searches_proposal_reference(self):
        store = self.store()
        refs = [f"{i:064x}" for i in range(205)]
        with store.db:
            for ref in refs:
                store.create_attempt("book", "write", proposal_ref=ref, state="APPLIED", in_transaction=True)
            store.db.execute("UPDATE attempts SET created=10")  # All pages require the secondary cursor key.
        rows, cursor = [], None
        for size in (100, 100, 5):
            page = store.attempt_history_page(cursor=cursor)
            self.assertEqual(len(page), size)
            rows.extend(page)
            cursor = (page[-1][4], page[-1][0])
        self.assertCountEqual((row[2] for row in rows), refs)
        self.assertEqual(store.attempt_history_page(ref=refs[137], limit=1)[0][2], refs[137])

    def test_existing_history_gains_the_paging_index_on_open(self):
        store = self.store()
        with store.db:
            store.db.execute("DROP INDEX attempts_created_attempt")
        store.db.close()
        reopened = self.store()
        self.assertEqual(
            reopened.db.execute(
                "SELECT name FROM sqlite_schema WHERE type='index' AND name='attempts_created_attempt'"
            ).fetchone(),
            ("attempts_created_attempt",),
        )
        self.assertEqual(reopened.db.execute("PRAGMA user_version").fetchone()[0], access.HISTORY_VERSION)

    def test_history_page_uses_typed_attempt_history(self):
        store = self.store()
        for state in ("APPLIED", "REJECTED_NOT_APPLIED", "UNKNOWN"):
            store.create_attempt("book", "read", state=state)
        for status, expected in (("applied", 1), ("failure", 1), ("unresolved_or_failure", 2)):
            self.assertEqual(len(store.attempt_history_page(status_class=status, book="book")), expected)

    def test_owned_digest_and_semantic_append_reservations_are_atomic(self):
        store = self.store()
        key = "append:v3:" + "a" * 64
        self.assertTrue(store.reserve_owned("digest-1", "att-one", "proposal-1", ["op-1"], key, book="book-one"))
        self.assertEqual(
            store.db.execute("SELECT * FROM reservations WHERE digest='digest-1'").fetchall(), [("digest-1",)]
        )
        self.assertEqual(
            store.db.execute(
                "SELECT owner_attempt,proposal_ref,selected_op_ids FROM reservation_owners WHERE digest='digest-1'"
            ).fetchone(),
            ("att-one", "proposal-1", '["op-1"]'),
        )
        self.assertFalse(store.reserve_owned("digest-2", "att-two", "proposal-2", ["op-2"], key, book="book-one"))
        self.assertIsNone(store.db.execute("SELECT 1 FROM reservations WHERE digest='digest-2'").fetchone())
        self.assertTrue(store.reserve_owned("digest-1", "att-one", "proposal-1", ["op-2"], key, book="book-one"))
        self.assertEqual(
            store.db.execute("SELECT selected_op_ids FROM reservation_owners WHERE digest='digest-1'").fetchone(),
            ('["op-2"]',),
        )

        # A reservation with missing ownership metadata cannot be adopted.
        store.db.execute("INSERT INTO reservations VALUES('opaque')")
        self.assertFalse(store.reserve_owned("opaque", "att-one", "proposal-1", ["op-1"]))
        self.assertEqual(store.release_append_reservation("att-one"), 1)
        self.assertEqual(store.db.execute("SELECT COUNT(*) FROM reservations WHERE digest='digest-1'").fetchone(), (1,))
        with self.assertRaises(ValueError):
            store.reserve_owned("digest-3", "att-three", "proposal-3", ["duplicate", "duplicate"])

    def test_gas_candidate_intent_and_attempt_transition_are_atomic(self):
        store = self.store()
        for finish, state, effect, intent, status in (
            (store.finish_gas_candidate_intent, "EXPORTED", "exported", "EXPORTED", "候補出力済み"),
            (store.abort_gas_candidate_intent, "REJECTED_NOT_APPLIED", "none", "ABORTED", "候補出力前に停止"),
        ):
            key, candidate = intent, intent[0].lower() * 32
            store.log("book", "候補準備", "GAS", attempt_id=key)
            attempt = store.create_attempt("book", "gas", state="READY")
            store.create_gas_candidate_intent(attempt, key, candidate, "d" * 64, "rel-base", 3, 2)
            with self.assertRaises(sqlite3.DatabaseError):
                finish(attempt, "missing-job")
            self.assertEqual(store.gas_candidate_intent(attempt), (candidate, "d" * 64, "rel-base", "INTENT"))
            self.assertEqual(store.attempt(attempt)[6:10], ("DISPATCHING", 3, 2, ""))
            finish(attempt, key)
            self.assertEqual(store.gas_candidate_intent(attempt)[3], intent)
            self.assertEqual(store.attempt(attempt)[6:10], (state, 3, 2, effect))
            self.assertEqual(store.db.execute("SELECT status FROM jobs WHERE digest=?", (key,)).fetchone(), (status,))

    def test_gas_candidate_veto_check_runs_inside_atomic_transaction(self):
        store = self.store()
        key, candidate = "veto-check", "e" * 32
        store.log("book", "候補準備", "GAS", attempt_id=key)
        attempt = store.create_attempt("book", "gas", state="READY")

        def reject():
            self.assertTrue(store.db.in_transaction)
            raise ValueError("vetoed")

        with self.assertRaisesRegex(ValueError, "vetoed"):
            store.create_gas_candidate_intent(
                attempt,
                key,
                candidate,
                "d" * 64,
                "rel-base",
                1,
                0,
                check_veto=reject,
            )
        self.assertIsNone(store.gas_candidate_intent(attempt))
        self.assertEqual(store.attempt(attempt)[6], "READY")
        self.assertEqual(store.db.execute("SELECT status FROM jobs WHERE digest=?", (key,)).fetchone(), ("候補準備",))

    def test_foreign_keys_are_enforced_on_store_connection(self):
        store = self.store()
        with self.assertRaises(sqlite3.IntegrityError):
            store.db.execute(
                "INSERT INTO publication_intents VALUES('missing-attempt', 'p', 'demo', 'cells', 'loc', 'd', '{}', 'PENDING')"
            )
        attempt = store.create_attempt("book", "read", state="PREPARED")
        store.db.execute(
            "INSERT INTO publication_intents VALUES(?, 'p', 'demo', 'cells', 'loc', 'd', '{}', 'PENDING')",
            (attempt,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            store.db.execute("DELETE FROM attempts WHERE attempt_id=?", (attempt,))
