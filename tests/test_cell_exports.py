"""No real keys, approval records, spreadsheets or project directories."""

import hashlib
import json
import os
import sqlite3
from unittest.mock import patch

from offline import OfflineProject
from spsheet_core import access, projects
from spsheet_get import cell_exports, cli, execution, gas, gas_records, redact, structure

SID = "A" * 30


class PublicationTest(OfflineProject):
    def setUp(self):
        super().setUp()
        self.client = self.enterContext(patch("spsheet_core.google.reader"))
        self.payload = {
            "format_version": 2,
            "spreadsheet_id": SID,
            "cells": [
                {
                    "sheet": "Tab",
                    "cell": "A1",
                    "source": "input",
                    "value_type": "string",
                    "value": "synthetic-value",
                    "display_value": "synthetic-value",
                }
            ],
        }
        self.request = ["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        self.review = {"ok": True, "release": (self.payload, "selection.json")}

    def test_private_is_not_in_project_or_mergeable(self):
        saved = cell_exports.save_private(self.payload)
        self.assertEqual(saved.parent, self.home / "private")
        self.assertEqual(list(self.project.rglob("*.json")), [])
        self.assertEqual(structure.load_reviewed_cells_document(saved, SID)["cells"], self.payload["cells"])
        self.assertFalse((self.project / "shared").exists())
        for folder in ["reviewed", "shared"]:
            (self.project / folder).mkdir(exist_ok=True)
            (self.project / folder / saved.name).write_bytes(saved.read_bytes())
        with self.assertRaises(ValueError):
            cell_exports.read_shared(self.project / "shared" / saved.name, SID)
        self.assertNotIn(saved.name, self.out.getvalue() + self.err.getvalue())

    def test_pseudonym_bundle_reproduces_labels_without_raw_names(self):
        names = cell_exports.project_pseudonyms(self.project)
        names.remember(SID, {"sheets": [{"name": "Synthetic tab", "sheet_id": 4}], "named_ranges": []})
        cell_exports.save_index(self.project, names)
        exported = cell_exports.export_project_pseudonyms(self.project)
        self.assertNotIn(b"Synthetic tab", exported)
        self.assertNotIn(SID.encode(), exported)
        other = projects.project("collaborator", create=True)
        cell_exports.import_project_pseudonyms(other, exported)
        restored = cell_exports.project_pseudonyms(other)
        self.assertEqual(names.sheet(SID, "Synthetic tab"), restored.sheet(SID, "Synthetic tab"))
        cell_exports.import_project_pseudonyms(other, exported)  # The same scheme again is harmless.
        different = projects.project("different", create=True)
        cell_exports.project_pseudonyms(different)  # A key of its own, created on first use.
        with self.assertRaises(ValueError):
            cell_exports.import_project_pseudonyms(different, exported)

    def test_pseudonyms_survive_renaming_the_project_folder(self):
        names = cell_exports.project_pseudonyms(self.project)
        label = names.cell_value("ID", "string", "synthetic")
        renamed = self.project.with_name("renamed-project")
        self.project.rename(renamed)
        moved = projects.project("renamed-project")
        self.assertEqual(cell_exports.project_pseudonyms(moved).cell_value("ID", "string", "synthetic"), label)

    def test_pseudonym_bundle_keeps_folded_name_collisions_ambiguous(self):
        names = cell_exports.project_pseudonyms(self.project)
        names.remember(
            SID, {"sheets": [{"name": "Tab", "sheet_id": 1}, {"name": "TAB", "sheet_id": 2}], "named_ranges": []}
        )
        cell_exports.save_index(self.project, names)
        exported = cell_exports.export_project_pseudonyms(self.project)
        self.assertIn(b"null", exported)
        other = projects.project("collaborator", create=True)
        cell_exports.import_project_pseudonyms(other, exported)
        restored = cell_exports.project_pseudonyms(other)
        for title in ("Tab", "TAB", "tab"):
            self.assertEqual(names.sheet(SID, title), restored.sheet(SID, title))
        self.assertNotEqual(restored.sheet(SID, "Tab"), restored.sheet(SID, "TAB"))
        self.assertTrue(restored.sheet(SID, "tab").startswith("〈未解決シート_"))
        for number, label in enumerate((1, [], {})):
            broken = projects.project(f"broken{number}", create=True)
            with self.subTest(label=label), self.assertRaises(ValueError):
                cell_exports.import_project_pseudonyms(broken, exported.replace(b"null", json.dumps(label).encode(), 1))
            with self.assertRaises(ValueError):
                cell_exports.export_project_pseudonyms(broken)

    def test_pseudonym_identity_rejects_link_without_overwriting_target(self):
        target = self.folder / "linked-marker-target"
        target.write_text("preserve this file", encoding="ascii")
        marker = self.project / cell_exports.PROJECT_ID_FILE
        try:
            marker.symlink_to(target)
        except OSError:
            self.skipTest("file symlinks unavailable")

        with self.assertRaises(ValueError):
            cell_exports.project_pseudonyms(self.project)
        self.assertEqual(target.read_text(encoding="ascii"), "preserve this file")

    def test_pseudonym_identity_rejects_hardlink_without_overwriting_target(self):
        target = self.folder / "hardlinked-marker-target"
        target.write_text("preserve this file", encoding="ascii")
        marker = self.project / cell_exports.PROJECT_ID_FILE
        try:
            os.link(target, marker)
        except OSError:
            self.skipTest("hard links unavailable")

        with self.assertRaises(ValueError):
            cell_exports.project_pseudonyms(self.project)
        self.assertEqual(target.read_text(encoding="ascii"), "preserve this file")

    def test_pseudonym_bundle_rejects_malformed_input_without_partial_install(self):
        other = projects.project("malformed", create=True)
        with self.assertRaises(ValueError):
            cell_exports.import_project_pseudonyms(other, b'{"format_version":1}')
        with self.assertRaises(ValueError):
            cell_exports.export_project_pseudonyms(other)

    def test_publish_clears_pending_name_when_pre_exposure_fails_without_publisher(self):
        with patch.object(cell_exports, "publish_bytes", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                cell_exports.publish(self.project, self.payload, name="retryable.json")
        # Name must remain available because nothing was exposed.
        path = cell_exports.publish(self.project, self.payload, name="retryable.json")
        self.assertEqual(path.name, "retryable.json")
        self.assertTrue(path.exists())

    def test_legacy_pseudonym_key_stops_before_marker_or_new_key(self):
        other = projects.project("marker-fail", create=True)
        legacy = os.path.normcase(str(other.absolute()))
        with cell_exports._registry() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL)")
            db.execute("INSERT INTO project_keys VALUES (?, ?)", (legacy, b"k" * 32))
        with self.assertRaisesRegex(ValueError, "migrate_history"):
            cell_exports.project_pseudonyms(other)
        self.assertFalse((other / cell_exports.PROJECT_ID_FILE).exists())
        with cell_exports._registry() as db:
            self.assertEqual(db.execute("SELECT project, key FROM project_keys").fetchall(), [(legacy, b"k" * 32)])

    def test_legacy_pseudonym_key_blocks_gas_identity_and_import(self):
        other = projects.project("legacy-gas", create=True)
        legacy = os.path.normcase(str(other.absolute()))
        with cell_exports._registry() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL)")
            db.execute("INSERT INTO project_keys VALUES (?, ?)", (legacy, b"k" * 32))
        with self.assertRaisesRegex(ValueError, "migrate_history"):
            cell_exports.gas_project_id(other)
        cell_exports.project_pseudonyms(self.project)
        exported = cell_exports.export_project_pseudonyms(self.project)
        with self.assertRaisesRegex(ValueError, "migrate_history"):
            cell_exports.import_project_pseudonyms(other, exported)
        self.assertFalse((other / cell_exports.PROJECT_ID_FILE).exists())
        with cell_exports._registry() as db:
            # Only this project's own key row and the legacy row exist.
            self.assertEqual(db.execute("SELECT count(*) FROM project_keys").fetchone(), (2,))
            self.assertEqual(
                db.execute("SELECT key FROM project_keys WHERE project=?", (legacy,)).fetchone(), (b"k" * 32,)
            )

    def test_legacy_key_matching_the_marker_key_keeps_working(self):
        names = cell_exports.project_pseudonyms(self.project)
        label = names.cell_value("ID", "string", "synthetic")
        identity = projects.project_id(self.project, create=False)
        legacy = os.path.normcase(str(self.project.absolute()))
        with cell_exports._registry() as db, db:
            (key,) = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
            db.execute("INSERT INTO project_keys VALUES (?, ?)", (legacy, key))
        self.assertEqual(cell_exports.project_pseudonyms(self.project).cell_value("ID", "string", "synthetic"), label)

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
        with patch.object(execution, "_review_cells", return_value=self.review):
            self.assertEqual(cli.main(self.request), 0)
        path = self.project / "shared/selection.json"
        _, args = execution.read_request("structure", [SID, "--project", "demo", "--reviewed-cells", path.name])
        with patch.object(structure, "extract", return_value=("{}", 0)) as extract:
            execution.fetch_structure(args, connect=self.client)
            self.assertEqual(extract.call_args.args[2], self.payload["cells"])
        self.client.reset_mock()
        path.write_text("{}", encoding="utf8")
        with self.assertRaises(execution.Rejected):
            execution.fetch_structure(args, connect=self.client)
        self.client.assert_not_called()

    def test_revocation_before_publication_leaves_no_export(self):
        def revoke(_args, **_):
            store = self.history()
            store.update(SID, {"cells": ("禁止", 0)})
            self.assertEqual(store.mode(SID, "cells"), "禁止")
            return self.review

        with (
            patch.object(execution, "_review_cells", side_effect=revoke) as review,
            patch.object(access, "record_error") as errors,
        ):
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

    def test_verification_paths_create_nothing_for_an_unshared_project(self):
        # No home, registry, key row or marker exists yet (OfflineProject only
        # created the project folder). Every read/verify entry point must refuse
        # or report absence without creating any of them.
        before = sorted(p.relative_to(self.project).as_posix() for p in self.project.rglob("*"))
        with self.assertRaises(ValueError):
            cell_exports.project_pseudonyms(self.project, create=False)
        with self.assertRaises(ValueError):
            cell_exports.read_shared(self.project / "shared" / "never.json", SID)
        with self.assertRaises(ValueError):
            cell_exports.verify_shared(self.project, "never.json", SID, kind="cells")
        self.assertIsNone(gas_records.active_gas_release(self.project, "script"))
        folder = self.project / "sources" / "script" / "releases" / "release-1"
        self.assertIsNone(gas_records._gas_original_record(folder))
        self.assertIsNone(gas_records.gas_receipt(folder))
        with self.assertRaises(gas.VerifyFailed) as failure:
            gas.verified_contents(self.project, SID, redact.Pseudonyms(b"k" * 32))
        self.assertEqual(failure.exception.reason, "gas_release_missing")
        self.assertFalse(self.home.exists())
        self.assertFalse((self.home / "releases.sqlite").exists())
        self.assertFalse((self.project / cell_exports.PROJECT_ID_FILE).exists())
        self.assertEqual(before, sorted(p.relative_to(self.project).as_posix() for p in self.project.rglob("*")))

    def test_receipt_commit_failure_withdraws_published_file_and_frees_name(self):
        from contextlib import closing

        class FailSecondCommit:
            def __init__(self, conn):
                self._conn, self.commits = conn, 0

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def commit(self):
                self.commits += 1
                if self.commits == 2:  # the receipt commit after the file is visible
                    raise sqlite3.OperationalError("disk full")
                return self._conn.commit()

        real_registry = cell_exports._registry
        with patch.object(
            cell_exports, "_registry", side_effect=lambda: closing(FailSecondCommit(real_registry().thing))
        ):
            with self.assertRaises(sqlite3.OperationalError):
                cell_exports.publish(self.project, self.payload, name="second-commit.json")
        target = self.project / "shared" / "second-commit.json"
        self.assertFalse(target.exists())
        key = (projects.project_id(self.project, create=False), "shared/second-commit.json")
        with real_registry() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM pending_cells WHERE project=? AND path=?", key).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM releases WHERE project=? AND path=?", key).fetchone())
        # The name is free again and the retry publishes a verifiable file.
        path = cell_exports.publish(self.project, self.payload, name="second-commit.json")
        self.assertEqual(cell_exports.read_shared(path, SID), path.read_bytes())

    def test_commit_failure_cleans_up_unattested_shared_file(self):
        class FailingCommit:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def commit(self):
                raise sqlite3.OperationalError("disk full")

        import sqlite3
        from contextlib import closing

        real_registry = cell_exports._registry
        with patch.object(cell_exports, "_registry", side_effect=lambda: closing(FailingCommit(real_registry().thing))):
            with self.assertRaises(sqlite3.OperationalError):
                cell_exports.publish(self.project, self.payload, name="orphan.json")
        self.assertFalse((self.project / "shared" / "orphan.json").exists())

    def test_confirmed_release_survives_project_move(self):
        with patch.object(execution, "_review_cells", return_value=self.review):
            self.assertEqual(cli.main(self.request), 0)
        target = self.project / "shared/selection.json"
        raw, digest = target.read_bytes(), hashlib.sha256(target.read_bytes()).hexdigest()
        self.project.rename(self.project.with_name("moved-demo"))
        moved = projects.project("moved-demo")
        self.assertEqual(cell_exports.read_shared(moved / "shared/selection.json", SID), raw)
        path, verified, doc = cell_exports.verify_shared(moved, "selection.json", SID, kind="cells")
        self.assertEqual((verified, len(doc["cells"])), (digest, 1))
        self.assertEqual(path, moved / "shared/selection.json")

    def test_legacy_release_rows_prompt_migration_then_verify_after_move(self):
        from contextlib import closing

        from scripts import migrate_history as migration

        with patch.object(execution, "_review_cells", return_value=self.review):
            self.assertEqual(cli.main(self.request), 0)
        target = self.project / "shared/selection.json"
        raw = target.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        legacy_path = os.path.normcase(str(target.absolute()))
        with closing(sqlite3.connect(self.home / "releases.sqlite")) as db, db:
            db.execute("DROP TABLE releases")
            db.execute("CREATE TABLE releases (path TEXT PRIMARY KEY, book TEXT, digest TEXT)")
            db.execute("INSERT INTO releases VALUES (?,?,?)", (legacy_path, SID, digest))
            db.execute("DROP TABLE pending_cells")
            db.execute("CREATE TABLE pending_cells (path TEXT PRIMARY KEY)")
            db.execute("INSERT INTO pending_cells VALUES (?)", (legacy_path,))
        # The body never falls back to old rows: reads and new shares stop
        # and prompt the one-shot migration instead.
        with self.assertRaisesRegex(ValueError, "migrate_history"):
            cell_exports.read_shared(target, SID)
        with self.assertRaisesRegex(ValueError, "migrate_history"):
            cell_exports.publish(self.project, self.payload, name="another.json")
        migration.migrate(self.home)
        identity = projects.project_id(self.project, create=False)
        with closing(sqlite3.connect(self.home / "releases.sqlite")) as db:
            self.assertEqual(
                db.execute("SELECT * FROM releases").fetchall(), [(identity, "shared/selection.json", SID, digest)]
            )
            self.assertEqual(
                db.execute("SELECT * FROM pending_cells").fetchall(), [(identity, "shared/selection.json")]
            )
        self.project.rename(self.project.with_name("moved-demo"))
        moved = projects.project("moved-demo")
        self.assertEqual(cell_exports.read_shared(moved / "shared/selection.json", SID), raw)
        _path, verified, doc = cell_exports.verify_shared(moved, "selection.json", SID, kind="cells")
        self.assertEqual((verified, len(doc["cells"])), (digest, 1))
        # Re-running the migration changes nothing.
        migration.migrate(self.home)
        with closing(sqlite3.connect(self.home / "releases.sqlite")) as db:
            self.assertEqual(
                db.execute("SELECT * FROM releases").fetchall(), [(identity, "shared/selection.json", SID, digest)]
            )
