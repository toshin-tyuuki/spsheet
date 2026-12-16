"""Real filesystem and independent SQLite connections, no Google calls."""
from contextlib import chdir
import hashlib
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core import access, projects
from spsheet_get import cell_exports, cli, execution, gas
from spsheet_get.publication import Publication


class PublicationTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.object(access, "home", return_value=root / "private"))
        self.project = projects.project("demo", create=True)
        self.path = self.project / "data" / "structure-20261215-123456-123456.json"
        self.store = access.Store(root / "history.sqlite")
        self.other = access.Store(root / "history.sqlite")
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
        link = os.link

        def expose(src, dest):
            self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.revoke()
            link(src, dest)

        with patch.object(os, "link", expose):
            cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.revoke()
        self.gate.complete("PUBLISHED", "published")
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.assertEqual(self.other.publication_receipt(self.attempt),
                         ("demo", "structure", "data/" + self.path.name,
                          hashlib.sha256(b"{}").hexdigest(), "CONFIRMED"))

    def test_manual_header_is_representable_before_publication(self):
        book = "A" * 30
        home = access.home()
        home.mkdir(exist_ok=True)
        store = access.Store(home / "history.sqlite")
        self.addCleanup(store.db.close)
        self.enterContext(patch.object(access.protection, "warning", return_value=None))
        payload = {"spreadsheet_id": book, "cells": [{"sheet": "Tab", "cell": "A1", "value": "synthetic"}]}
        args = ["request", "header", "--project", "demo", "--id", book,
                "--suggest", "Tab!A1", "--result-format=json"]
        for name in (None, "manual.json", "header-20261215-123456-123456-abcdef1234.json"):
            output = io.StringIO()
            with self.subTest(name=name), patch.object(execution, "_review_cells",
                    return_value={"ok": True, "release": (payload, name)}), \
                    redirect_stdout(output), redirect_stderr(io.StringIO()):
                code = cli.main(args + (["--save-as", name] if name else []))
                result = json.loads(output.getvalue())
                attempt = store.find_attempt(result["request_ref"])
                receipt = store.publication_receipt(attempt[0])
                if name == "manual.json":
                    self.assertEqual(code, 1)
                    self.assertIsNone(receipt)
                    self.assertFalse((self.project / "shared" / name).exists())
                    continue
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
        with patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, None)}), \
                patch.object(Publication, "complete", corrupt_handoff), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = cli.main(args)
        result = json.loads(output.getvalue())
        self.assertEqual((code, result["effect"]), (0, "published"))
        self.assertNotIn("public_artifact_ref", result)
        self.assertEqual(store.publication_receipt(store.find_attempt(result["request_ref"])[0])[-1], "CONFIRMED")

    def test_json_handoff_for_each_scope(self):
        book = "A" * 30
        home = access.home()
        home.mkdir(exist_ok=True)
        store = access.Store(home / "history.sqlite")
        self.addCleanup(store.db.close)
        store.update(book, {"structure": ("許可", 0), "header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        self.enterContext(patch.object(access.protection, "warning", return_value=None))
        client = self.enterContext(patch.object(execution.google, "reader")).return_value
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0,
                 "gridProperties": {"rowCount": 1, "columnCount": 2}}
        client.http_client.fetch_sheet_metadata.return_value = {
            "spreadsheetId": book, "sheets": [{"properties": props, "data": [
                {"rowData": [{"values": [{"userEnteredValue": {"stringValue": "synthetic"}}]}]}]}]}
        self.enterContext(patch.object(execution.structure, "extract", return_value=("{}", 0)))
        payload = {"spreadsheet_id": book, "cells": [{"sheet": "Tab", "cell": "A1", "value": "synthetic"}]}
        self.enterContext(patch.object(execution, "_review_cells",
                                       return_value={"ok": True, "release": (payload, "cell.json")}))
        folder = gas.ensure_folder(self.project, book)
        (folder / "gas" / "Code.gs").write_text("function hello() {}", encoding="utf-8")
        self.enterContext(patch.object(gas, "review", side_effect=lambda project, sid, level, names, *_a, **_k:
                                       gas.prepare(project, sid, level, names)))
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
                attempt, = store.db.execute("SELECT attempt_id FROM attempts WHERE request_ref=?",
                                            (result["request_ref"],)).fetchone()
                self.assertEqual(store.publication_receipt(attempt)[2:], (ref["locator"], ref["sha256"], "CONFIRMED"))

    def test_receipt_failure_preserves_unresolved_intent(self):
        cell_exports.publish_bytes(self.path, b"{}", self.gate)
        self.store.db.execute("""CREATE TRIGGER broken BEFORE UPDATE ON publication_intents
            BEGIN SELECT RAISE(ABORT, 'disk failure'); END""")
        with self.assertRaises(sqlite3.Error):
            self.gate.complete("PUBLISHED", "published")
        self.assertEqual(self.other.attempt(self.attempt)[6], "VISIBLE_UNCONFIRMED")
        self.assertEqual(self.other.publication_receipt(self.attempt)[-1], "PENDING")
        self.assertEqual(self.path.read_bytes(), b"{}")
