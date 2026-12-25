"""Real filesystem and independent SQLite connections, no Google calls."""

import hashlib
import io
import json
import sqlite3
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_core import access, projects
from spsheet_get import cell_exports, cli, execution, gas
from spsheet_get.publication import Publication


class PublicationTest(OfflineProject):
    def setUp(self):
        super().setUp()
        self.path = self.project / "data" / "structure-20261215-123456-123456.json"
        self.store = access.Store(self.folder / "history.sqlite")
        self.other = access.Store(self.folder / "history.sqlite")
        for store in (self.store, self.other):
            self.addCleanup(store.db.close)
        self.other.db.execute("PRAGMA busy_timeout=0")
        self.store.update("book", {"structure": ("許可", 0)})
        self.attempt = self.store.create_attempt("book", "read")
        self.gate = Publication(self.store, self.attempt, self.project, "structure")
        self.gate.basis["book_rev"] = self.store.policy_revision("book")

        def check():
            if self.store.policy_revision("book") != self.gate.basis["book_rev"]:
                raise ValueError("stale")

        self.gate.check = check

    def revoke(self):
        self.other.update("book", {"structure": ("禁止", 0)})

    def test_revocation_during_private_stage_blocks_link(self):
        import os

        sync = os.fsync

        def revoke(fd):
            sync(fd)
            self.assertFalse(self.path.exists())
            self.revoke()

        with patch.object(os, "fsync", revoke), self.assertRaisesRegex(ValueError, "stale"):
            cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.gate.complete("ABORTED_PRE_SEND", "none")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "ABORTED")

    def test_visibility_precedes_later_management_commit(self):
        import os

        # On POSIX, creating the project ID also calls os.link.
        projects.project_id(self.project, create=True)
        link = os.link

        def expose(src, dest):
            self.assertEqual(dest, self.path)
            self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.revoke()
            link(src, dest)

        with patch.object(os, "link", expose):
            cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.revoke()
        self.gate.complete("PUBLISHED", "published")
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.assertEqual(
            self.other.publication_receipt(self.attempt),
            ("demo", "structure", "data/" + self.path.name, hashlib.sha256(b"{}").hexdigest(), "CONFIRMED"),
        )

    def test_receipt_failure_preserves_unresolved_intent(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.store.db.execute("""CREATE TRIGGER broken BEFORE UPDATE ON publication_intents
            BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.gate.complete("PUBLISHED", "published")
        self.assertEqual(self.other.attempt(self.attempt)[6], "VISIBLE_UNCONFIRMED")
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.path.read_bytes(), b"{}")

    def next_share(self):
        """Starting the next share in this project settles what was left behind."""
        return Publication(self.store, self.store.create_attempt("book", "read"), self.project, "structure")

    def test_next_share_confirms_placed_file(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.next_share()
        self.assertEqual(
            self.other.publication_receipt(self.attempt),
            ("demo", "structure", "data/" + self.path.name, hashlib.sha256(b"{}").hexdigest(), "CONFIRMED"),
        )
        self.assertEqual(self.other.attempt(self.attempt)[6], "PUBLISHED")
        self.assertEqual(self.other.attempt(self.attempt)[9], "published")

    def test_next_share_aborts_missing_file(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.path.unlink()
        self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "ABORTED")
        self.assertEqual(self.other.attempt(self.attempt)[6], "ABORTED_PRE_SEND")
        self.assertEqual(self.other.attempt(self.attempt)[9], "none")

    def unreadable(self, target):
        lstat = Path.lstat

        def refuse(path):
            if path == target:
                raise PermissionError
            return lstat(path)

        return patch.object(Path, "lstat", refuse)

    def test_a_file_that_cannot_be_examined_is_not_taken_as_unpublished(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        with self.unreadable(self.path):
            self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[6], "VISIBLE_UNCONFIRMED")
        self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "CONFIRMED")

    def test_a_cell_share_that_cannot_be_examined_keeps_its_name(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-unreadable.json")
        identity, locator = self._crash_pending(path)
        with self.unreadable(path):
            self._next_cells_share(store, book)
        self.assertEqual(self._registry_rows(identity, locator), (None, (1,)))
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self._next_cells_share(store, book)
        self.assertEqual(cell_exports.read_shared(path, book), path.read_bytes())

    def test_next_share_leaves_mismatched_bytes(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.path.write_bytes(b"different")
        self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[6], "VISIBLE_UNCONFIRMED")
        self.assertEqual(self.other.attempt(self.attempt)[9], "possibly_visible")

    def test_next_share_leaves_symlink(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        target = self.folder / "linked-target.json"
        target.write_bytes(b"{}")
        self.path.unlink()
        try:
            self.path.symlink_to(target)
        except OSError:
            self.skipTest("file symlinks unavailable")
        self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[6], "VISIBLE_UNCONFIRMED")

    def _history_pending_gate(self):
        """A placed structure file whose index save failed after placement."""
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.gate.complete("HISTORY_PENDING", "published")
        self.assertEqual(self.other.attempt(self.attempt)[6], "HISTORY_PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[9], "published")
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")

    def test_next_share_confirms_history_pending_placed_file(self):
        self._history_pending_gate()
        self.next_share()
        self.assertEqual(
            self.other.publication_receipt(self.attempt),
            ("demo", "structure", "data/" + self.path.name, hashlib.sha256(b"{}").hexdigest(), "CONFIRMED"),
        )
        self.assertEqual(self.other.attempt(self.attempt)[6], "PUBLISHED")
        self.assertEqual(self.other.attempt(self.attempt)[9], "published")

    def test_next_share_leaves_history_pending_missing_file(self):
        self._history_pending_gate()
        self.path.unlink()
        self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[6], "HISTORY_PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[9], "published")

    def test_next_share_leaves_history_pending_mismatched_bytes(self):
        self._history_pending_gate()
        self.path.write_bytes(b"different")
        self.next_share()
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[6], "HISTORY_PENDING")
        self.assertEqual(self.other.attempt(self.attempt)[9], "published")

    def test_verify_shared_settles_pending_only_on_writable_path(self):
        book = "A" * 30
        store = self.history()
        payload = {
            "format_version": 2,
            "spreadsheet_id": book,
            "cells": [
                {
                    "sheet": "Tab",
                    "cell": "A1",
                    "source": "input",
                    "value_type": "string",
                    "value": "synthetic",
                    "display_value": "synthetic",
                }
            ],
        }
        attempt = store.create_attempt(book, "read")
        gate = Publication(store, attempt, self.project, "cells")
        gate.check = lambda: None
        path = cell_exports.publish(self.project, payload, name="pending-cells.json", publisher=gate)
        # Completion recording never ran: the intent stays pending.
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(attempt)[6], "VISIBLE_UNCONFIRMED")
        # The read-only verification path refuses and writes nothing.
        with self.assertRaises(ValueError):
            cell_exports.verify_shared(self.project, "pending-cells.json", book, kind="cells")
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        # A writable verification settles it from the placed bytes and passes.
        verified_path, digest, doc = cell_exports.verify_shared(
            self.project, "pending-cells.json", book, kind="cells", store=store
        )
        self.assertEqual(verified_path, path)
        self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(len(doc["cells"]), 1)
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")
        self.assertEqual(store.attempt(attempt)[6], "PUBLISHED")
        self.assertEqual(store.attempt(attempt)[9], "published")

    def test_verify_shared_settles_history_pending_only_on_writable_path(self):
        book = "A" * 30
        store = self.history()
        payload = {
            "format_version": 2,
            "spreadsheet_id": book,
            "cells": [
                {
                    "sheet": "Tab",
                    "cell": "A1",
                    "source": "input",
                    "value_type": "string",
                    "value": "synthetic",
                    "display_value": "synthetic",
                }
            ],
        }
        attempt = store.create_attempt(book, "read")
        gate = Publication(store, attempt, self.project, "cells")
        gate.check = lambda: None
        path = cell_exports.publish(self.project, payload, name="history-pending-cells.json", publisher=gate)
        gate.complete("HISTORY_PENDING", "published")
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(attempt)[6], "HISTORY_PENDING")
        # The read-only verification path refuses and writes nothing.
        with self.assertRaises(ValueError):
            cell_exports.verify_shared(self.project, "history-pending-cells.json", book, kind="cells")
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(attempt)[6], "HISTORY_PENDING")
        # A writable verification settles it from the placed bytes and passes.
        verified_path, digest, doc = cell_exports.verify_shared(
            self.project, "history-pending-cells.json", book, kind="cells", store=store
        )
        self.assertEqual(verified_path, path)
        self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(len(doc["cells"]), 1)
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")
        self.assertEqual(store.attempt(attempt)[6], "PUBLISHED")
        self.assertEqual(store.attempt(attempt)[9], "published")

    def _placed_cells(self, store, name):
        book = "A" * 30
        payload = {
            "format_version": 2,
            "spreadsheet_id": book,
            "cells": [
                {
                    "sheet": "Tab",
                    "cell": "A1",
                    "source": "input",
                    "value_type": "string",
                    "value": "synthetic",
                    "display_value": "synthetic",
                }
            ],
        }
        attempt = store.create_attempt(book, "read")
        gate = Publication(store, attempt, self.project, "cells")
        gate.check = lambda: None
        path = cell_exports.publish(self.project, payload, name=name, publisher=gate)
        return path, book, attempt, gate

    def _crash_pending(self, path):
        """The state a process death after linking the file leaves behind:
        the intent stays PENDING, the releases row never committed, and the
        pending_cells row is still there."""
        identity = projects.project_id(self.project, create=False)
        locator = f"shared/{path.name}"
        with cell_exports._registry() as db, db:
            db.execute("DELETE FROM releases WHERE project=? AND path=?", (identity, locator))
            db.execute("INSERT OR IGNORE INTO pending_cells VALUES(?,?)", (identity, locator))
        return identity, locator

    def _registry_rows(self, identity, locator):
        with cell_exports._registry() as db:
            return (
                db.execute(
                    "SELECT project,path,book,digest FROM releases WHERE project=? AND path=?", (identity, locator)
                ).fetchone(),
                db.execute("SELECT 1 FROM pending_cells WHERE project=? AND path=?", (identity, locator)).fetchone(),
            )

    def _next_cells_share(self, store, book):
        return Publication(store, store.create_attempt(book, "read"), self.project, "cells")

    def test_next_share_supplements_release_after_crash_after_placement(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-after.json")
        identity, locator = self._crash_pending(path)
        with self.assertRaises(ValueError):
            cell_exports.read_shared(path, book)
        self._next_cells_share(store, book)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(cell_exports.read_shared(path, book), path.read_bytes())
        self.assertEqual(self._registry_rows(identity, locator), ((identity, locator, book, digest), None))
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")

    def test_verify_on_the_writable_path_settles_a_crash_after_placement(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-verify.json")
        self._crash_pending(path)
        with self.assertRaises(ValueError):
            cell_exports.verify_shared(self.project, path.name, book)
        self.assertEqual(cell_exports.verify_shared(self.project, path.name, book, store=store)[0], path)
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")

    def test_next_share_frees_name_after_crash_before_placement(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-before.json")
        identity, locator = self._crash_pending(path)
        path.unlink()
        self._next_cells_share(store, book)
        self.assertEqual(self._registry_rows(identity, locator), (None, None))
        self.assertEqual(store.publication_receipt(attempt)[-1], "ABORTED")
        # The name is usable again and the retry verifies.
        gate = self._next_cells_share(store, book)
        gate.check = lambda: None
        payload = {
            "format_version": 2,
            "spreadsheet_id": book,
            "cells": [
                {
                    "sheet": "Tab",
                    "cell": "A1",
                    "source": "input",
                    "value_type": "string",
                    "value": "synthetic",
                    "display_value": "synthetic",
                }
            ],
        }
        path = cell_exports.publish(self.project, payload, name="crash-before.json", publisher=gate)
        self.assertEqual(cell_exports.read_shared(path, book), path.read_bytes())
        gate.complete("PUBLISHED", "published")
        # The aborted first attempt under this name does not count against the confirmed one.
        self.assertEqual(cell_exports.verify_shared(self.project, path.name, book, store=store)[0], path)

    def test_registered_share_stays_published_after_its_file_is_removed(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "registered.json")
        path.unlink()
        with patch.object(cell_exports, "_registry_readonly", side_effect=OSError):
            self._next_cells_share(store, book)
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")  # An unreadable registry proves nothing.
        self._next_cells_share(store, book)
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")
        self.assertEqual((store.attempt(attempt)[6], store.attempt(attempt)[9]), ("PUBLISHED", "published"))

    def test_next_share_removes_the_staged_link_left_by_a_crash(self):
        store = self.history()
        path, book, _attempt, _gate = self._placed_cells(store, "crash-staged.json")
        identity, locator = self._crash_pending(path)
        staged = self.home / "release-staging" / ("a" * 32)
        staged.hardlink_to(path)
        unrelated = staged.with_name("b" * 32)
        unrelated.write_bytes(path.read_bytes())
        self._next_cells_share(store, book)
        self.assertFalse(staged.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(cell_exports.read_shared(path, book), path.read_bytes())
        self.assertIsNone(self._registry_rows(identity, locator)[1])

    def test_next_share_leaves_pending_when_placed_bytes_differ(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-differ.json")
        identity, locator = self._crash_pending(path)
        path.write_bytes(b"different")
        self._next_cells_share(store, book)
        self.assertEqual(self._registry_rows(identity, locator), (None, (1,)))
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        with self.assertRaises(ValueError):
            cell_exports.read_shared(path, book)

    def test_next_share_leaves_pending_when_file_present_without_intent(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-nointent.json")
        identity, locator = self._crash_pending(path)
        with store.db:
            store.db.execute("DELETE FROM publication_intents WHERE attempt_id=?", (attempt,))
        self._next_cells_share(store, book)
        self.assertEqual(self._registry_rows(identity, locator), (None, (1,)))
        with self.assertRaises(ValueError):
            cell_exports.read_shared(path, book)

    def test_next_share_frees_pending_without_file_or_intent(self):
        store = self.history()
        path, book, attempt, _gate = self._placed_cells(store, "crash-never.json")
        identity, locator = self._crash_pending(path)
        with store.db:
            store.db.execute("DELETE FROM publication_intents WHERE attempt_id=?", (attempt,))
        path.unlink()
        self._next_cells_share(store, book)
        self.assertEqual(self._registry_rows(identity, locator), (None, None))

    def test_next_share_leaves_pending_when_confirmed_but_file_missing(self):
        store = self.history()
        path, book, attempt, gate = self._placed_cells(store, "crash-confirmed.json")
        gate.complete("PUBLISHED", "published")
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")
        identity, locator = self._crash_pending(path)
        path.unlink()
        self._next_cells_share(store, book)
        self.assertEqual(self._registry_rows(identity, locator), (None, (1,)))
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")


class HandoffTest(OfflineProject):
    def test_manual_header_is_representable_before_publication(self):
        book = "A" * 30
        store = self.history()
        payload = {"spreadsheet_id": book, "cells": [{"sheet": "Tab", "cell": "A1", "value": "synthetic"}]}
        args = ["request", "header", "--project", "demo", "--id", book, "--suggest", "Tab!A1", "--result-format=json"]
        for name in (None, "manual.json", "header-20261215-123456-123456-abcdef1234.json"):
            output = io.StringIO()
            with (
                self.subTest(name=name),
                patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, name)}),
                redirect_stdout(output),
                redirect_stderr(io.StringIO()),
            ):
                code = cli.main(args + (["--save-as", name] if name else []))
                result = json.loads(output.getvalue())
                attempt = store.find_attempt(result["request_ref"])
                if name == "manual.json":
                    self.assertEqual(code, 2)
                    self.assertEqual((result["reason"], result["stage"]), ("read_arguments_invalid", "prepare"))
                    self.assertIn("--save-as", result["hint"])
                    self.assertIsNone(attempt)
                    self.assertFalse((self.project / "shared" / name).exists())
                    continue
                receipt = store.publication_receipt(attempt[0])
                self.assertEqual(code, 0, result)
                ref = result["public_artifact_ref"]
                self.assertEqual((ref["scope"], ref["locator"]), ("header", receipt[2]))
                self.assertEqual(receipt[-1], "CONFIRMED")
                self.assertEqual(hashlib.sha256((self.project / receipt[2]).read_bytes()).hexdigest(), ref["sha256"])
                if name:
                    self.assertEqual(ref["locator"], "shared/" + name)

        original = Publication.complete

        def corrupt_handoff(gate, state, effect):
            original(gate, state, effect)
            gate.ref["locator"] = "invalid"

        output = io.StringIO()
        with (
            patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, None)}),
            patch.object(Publication, "complete", corrupt_handoff),
            redirect_stdout(output),
            redirect_stderr(io.StringIO()),
        ):
            code = cli.main(args)
        result = json.loads(output.getvalue())
        self.assertEqual((code, result["effect"]), (0, "published"))
        self.assertNotIn("public_artifact_ref", result)
        self.assertEqual(store.publication_receipt(store.find_attempt(result["request_ref"])[0])[-1], "CONFIRMED")

    def test_json_handoff_for_each_scope(self):
        book = "A" * 30
        store = self.history()
        store.update(book, {"structure": ("許可", 0), "header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        client = self.enterContext(patch.object(execution.google, "reader")).return_value
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 2}}
        client.http_client.fetch_sheet_metadata.return_value = {
            "spreadsheetId": book,
            "sheets": [
                {
                    "properties": props,
                    "data": [{"rowData": [{"values": [{"userEnteredValue": {"stringValue": "synthetic"}}]}]}],
                }
            ],
        }
        self.enterContext(patch.object(execution.structure, "extract", return_value=("{}", 0)))
        payload = {"spreadsheet_id": book, "cells": [{"sheet": "Tab", "cell": "A1", "value": "synthetic"}]}
        self.enterContext(
            patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, "cell.json")})
        )
        folder = gas.ensure_folder(self.project, book)
        (folder / "gas" / "Code.gs").write_text("function hello() {}", encoding="utf-8")
        self.enterContext(
            patch.object(
                gas,
                "review",
                side_effect=lambda project, sid, names, *_a, **_k: gas.prepare(project, sid, "limited", names),
            )
        )
        for scope in ("structure", "cells", "header", "gas"):
            with self.subTest(scope=scope):
                args = [book] if scope == "structure" else ["--id", book]
                if scope in ("cells", "header"):
                    args.extend(["--suggest", "Tab!A1"])
                output = io.StringIO()
                with redirect_stdout(output), redirect_stderr(io.StringIO()):
                    code = cli.main(["request", scope, "--project", "demo", *args, "--result-format=json"])
                self.assertEqual(code, 0, output.getvalue())
                result = json.loads(output.getvalue())
                ref = result["public_artifact_ref"]
                self.assertEqual((ref["project"], ref["scope"]), ("demo", scope))
                path = self.project / ref["locator"]
                if scope == "gas":
                    path /= "manifest.json"
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), ref["sha256"])
                self.assertNotIn("synthetic", output.getvalue())
                attempt = store.find_attempt(result["request_ref"])[0]
                self.assertEqual(store.publication_receipt(attempt)[2:], (ref["locator"], ref["sha256"], "CONFIRMED"))

    def test_structure_index_failure_recovers_on_next_share(self):
        book = "A" * 30
        store = self.history()
        store.update(book, {"structure": ("許可", 0)})
        args = ["request", "structure", book, "--project", "demo", "--result-format=json"]
        attempts = []
        for _ in range(2):
            output = io.StringIO()
            with (
                patch.object(execution.google, "reader", return_value=object()),
                patch.object(execution.structure, "extract", return_value=("{}", 0)),
                patch.object(execution.cell_exports, "save_index", side_effect=OSError("synthetic index failure")),
                redirect_stdout(output),
                redirect_stderr(io.StringIO()),
            ):
                code = cli.main(args)
            self.assertEqual(code, 3, output.getvalue())
            result = json.loads(output.getvalue())
            self.assertEqual(result["status"], "published_unrecorded")
            attempts.append(store.find_attempt(result["request_ref"])[0])
        # The second share settles the first from its placed bytes even though
        # the index save failed again; the first result never claimed the
        # index succeeded, and the second attempt is left pending on its own.
        self.assertEqual(store.attempt(attempts[0])[6], "PUBLISHED")
        self.assertEqual(store.publication_receipt(attempts[0])[-1], "CONFIRMED")
        self.assertEqual(store.attempt(attempts[1])[6], "HISTORY_PENDING")
        self.assertEqual(store.publication_receipt(attempts[1])[-1], "PENDING")
        self.assertEqual(len(list((self.project / "data").glob("structure-*.json"))), 2)
