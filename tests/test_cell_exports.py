"""No real keys, approval records, spreadsheets or project directories."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core import access, projects
from spsheet_get import cell_exports, cli, execution, structure

SID = "A" * 30


class PublicationTest(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = base / "isolated"
        workspace = base / "workspace"
        workspace.mkdir()
        self.enterContext(chdir(workspace))
        self.enterContext(patch.object(access, "home", return_value=self.home))
        self.enterContext(patch.object(access.protection, "warning", return_value=None))
        self.client = self.enterContext(patch("spsheet_core.google.reader"))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.project = projects.project("demo", create=True)
        self.payload = {"spreadsheet_id": SID, "cells": [
            {"sheet": "Tab", "cell": "A1", "source": "input", "value_type": "string",
             "value": "synthetic-value", "display_value": "synthetic-value"}]}
        self.request = ["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        self.review = {"ok": True, "release": (self.payload, "selection.json")}

    def test_private_is_not_in_project_or_mergeable(self):
        saved = cell_exports.save_private(self.payload)
        self.assertEqual(saved.parent, self.home / "private")
        self.assertEqual(list(self.project.rglob("*.json")), [])
        self.assertEqual(structure.load_reviewed_cells(saved, SID), self.payload["cells"])
        self.assertFalse((self.project / "shared").exists())
        for folder in ["reviewed", "shared"]:
            (self.project / folder).mkdir(exist_ok=True)
            (self.project / folder / saved.name).write_bytes(saved.read_bytes())
        with self.assertRaises(ValueError):
            cell_exports.read_shared(self.project / "shared" / saved.name, SID)
        self.assertNotIn(saved.name, self.out.getvalue() + self.err.getvalue())

    def test_confirmed_release_is_bound_to_file_project_and_book(self):
        with patch.object(execution, "_review_cells", return_value=self.review):
            self.assertEqual(cli.main(self.request), 0)
        target = self.project / "shared/selection.json"
        self.assertIn("shared/selection.json", self.out.getvalue())
        self.assertNotIn("synthetic-value", self.out.getvalue() + self.err.getvalue())
        self.assertEqual(cell_exports.read_shared(target, SID), target.read_bytes())
        with self.assertRaises(FileExistsError):
            cell_exports.publish(self.project, self.payload, name=target.name)
        with self.assertRaises(ValueError):
            cell_exports.read_shared(target, "X" * 30)
        other = projects.project("other", create=True)
        (other / "shared").mkdir()
        copied = other / "shared" / target.name
        copied.write_bytes(target.read_bytes())
        with self.assertRaises(ValueError):
            cell_exports.read_shared(copied, SID)
        with patch.object(access, "home", return_value=self.home / "another-user"):
            with self.assertRaises(ValueError):
                cell_exports.read_shared(target, SID)
        target.write_bytes(target.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            cell_exports.read_shared(target, SID)

    def test_merge_checks_receipt_before_google_connection(self):
        path = cell_exports.publish(self.project, self.payload)
        _, args = execution.read_request("structure", [SID, "--project", "demo", "--reviewed-cells", path.name])
        with patch.object(structure, "extract", return_value=("{}", 0)) as extract:
            execution.fetch_structure(args)
            self.assertEqual(extract.call_args.args[2], self.payload["cells"])
        self.client.reset_mock()
        path.write_text("{}", encoding="utf8")
        with self.assertRaises(execution.Rejected):
            execution.fetch_structure(args)
        self.client.assert_not_called()

    def test_revocation_before_publication_leaves_no_export(self):
        def revoke(_args, **_):
            store = access.Store(self.home / "history.sqlite")
            try:
                store.update(SID, {"cells": ("禁止", 0)})
                self.assertEqual(store.mode(SID, "cells"), "禁止")
            finally:
                store.db.close()
            return self.review

        with patch.object(execution, "_review_cells", side_effect=revoke) as review, \
                patch.object(access, "record_error") as errors:
            self.assertEqual(cli.main(self.request), 1)
            review.assert_called_once()
            errors.assert_not_called()
        self.assertFalse((self.project / "shared").exists())
        self.assertFalse((self.home / "releases.sqlite").exists())

    def test_bad_name_or_link_does_not_redirect_publication(self):
        with self.assertRaises(ValueError):
            cell_exports.publish(self.project, self.payload, name="../escape.json")
        target = self.home / "other"
        target.mkdir(parents=True)
        try:
            (self.project / "shared").symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("symlink unavailable")
        with self.assertRaises(ValueError):
            cell_exports.publish(self.project, self.payload)
        self.assertFalse(list(target.iterdir()))

    def test_commit_failure_cleans_up_unattested_shared_file(self):
        class FailingCommit:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def commit(self):
                raise sqlite3.OperationalError("disk full")

            def close(self):
                self._conn.close()

        import sqlite3
        from contextlib import closing

        real_registry = cell_exports._registry
        with patch.object(cell_exports, "_registry",
                          side_effect=lambda: closing(FailingCommit(real_registry().thing))):
            with self.assertRaises(sqlite3.OperationalError):
                cell_exports.publish(self.project, self.payload, name="orphan.json")
        self.assertFalse((self.project / "shared" / "orphan.json").exists())
