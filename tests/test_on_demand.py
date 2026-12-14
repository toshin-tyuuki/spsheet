"""Exercise the real command dispatch and persistence with isolated clients."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core import access, projects
from spsheet_get import cli as read
from spsheet_get import execution
from spsheet_write import cli as write, engine
from test_changes import ADD, plan, op
from test_write import SID, metadata


class OnDemandTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.folder))
        projects.project("demo", create=True)
        self.enterContext(patch.object(access, "home", return_value=self.folder))
        self.warning = self.enterContext(patch.object(access.protection, "warning", return_value=None))
        self.reader = self.enterContext(patch("spsheet_core.google.reader"))
        self.writer = self.enterContext(patch("spsheet_core.google.writer"))
        self.writer.return_value.fetch_sheet_metadata.return_value = metadata()
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.store = engine.Store(self.folder / "history.sqlite")
        self.addCleanup(self.store.db.close)
        self.request = ["request", "structure", SID, "--project", "demo"]

    def test_offline_plan_and_protected_paths_never_connect(self):
        plan(ADD).save(Path("draft.json"))
        self.warning.return_value = "開発用の環境です．"
        self.assertEqual(write.main(["plan", "--changes", "draft.json", "-o", "plan.json"]), 0)
        self.warning.assert_not_called()
        self.assertEqual(write.main(["apply", "plan.json"]), 1)
        self.assertEqual(read.main(self.request), 1)
        self.warning.return_value = None
        self.store.update(SID, {"create": ("禁止", 0), "structure": ("禁止", 0)})
        self.assertEqual(read.main(self.request), 1)
        self.assertEqual(write.main(["apply", "plan.json"]), 1)
        self.reader.assert_not_called()
        self.writer.assert_not_called()

    def test_manual_replay_refused_after_remote_success_but_failed_record(self):
        self.store.update(SID, {"create": ("許可", 0)})
        plan(ADD).save(Path("draft.json"))
        with patch.object(engine.Store, "sent", side_effect=sqlite3.OperationalError("synthetic-private")):
            self.assertEqual(write.main(["plan", "--changes", "draft.json", "-o", "plan.json", "--send"]), 3)
        self.assertEqual(write.main(["apply", "plan.json"]), 1)
        self.assertIn("受付済み", self.out.getvalue())
        self.writer.return_value.batch_update.assert_called_once()
        self.assertNotIn("synthetic-private", self.out.getvalue() + self.err.getvalue())

    def test_pause_during_check_and_cross_tab_append(self):
        self.store.update(SID, {"append": ("許可", 0)}, append_ids=[3])
        proposal = plan(op("append", values=[[123]]))
        self.assertEqual(self.store.decide(proposal), "確認")
        self.store.update(SID, {}, append_ids=[0])
        self.assertEqual(self.store.decide(proposal), "許可")

        def pause(*args, **kwargs):
            self.store.set_paused(True)
            return metadata()

        self.writer.return_value.fetch_sheet_metadata.side_effect = pause
        self.assertEqual(write.send(proposal), 1)
        self.writer.return_value.batch_update.assert_not_called()
        self.assertTrue(self.store.paused())

    def test_revoke_structure_while_confirming(self):
        def deny(*_):
            self.store.update(SID, {"structure": ("禁止", 0)})
            return "limited"

        with patch.object(execution, "_choose_structure_disclosure", side_effect=deny):
            self.assertEqual(read.main(self.request), 1)
        self.reader.assert_not_called()

    def test_downgrade_during_fetch_discards_full_output(self):
        self.store.update(SID, {"structure": ("許可", 0)}, disclosure="full")

        def downgrade(_client, args, _reviewed):
            self.assertEqual(args.disclosure, "full")
            self.store.update(SID, {}, disclosure="limited")
            return "private-canary", 0

        with patch.object(execution.structure, "extract", side_effect=downgrade) as extract:
            self.assertEqual(read.main(self.request), 1)
            extract.assert_called_once()
        self.assertNotIn("private-canary", self.out.getvalue() + self.err.getvalue())
        self.assertFalse(list(Path("projects/demo/data").iterdir()))

    def test_local_save_and_revocation_never_publish_a_file_name(self):
        request = ["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "保存のみ"}):
            self.assertEqual(read.main(request), 1)
        self.assertEqual(self.store.history()[0][2], "保存のみ")

        def revoke(_args):
            self.store.update(SID, {"cells": ("禁止", 0)})
            return {"ok": True, "release": ({"spreadsheet_id": SID, "cells": []}, "private.json")}

        with patch.object(execution, "_review_cells", side_effect=revoke):
            self.assertEqual(read.main(request), 1)
        self.assertNotIn("private.json", self.out.getvalue() + self.err.getvalue())

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_dismissing_cell_request_before_opening_never_authenticates(self):
        import tkinter as tk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        original = execution.review_cells.CellReview
        observed = []

        def build(root, **kwargs):
            app = original(root, **kwargs)
            def dismiss():
                observed.append((app.id_entry.get(), app.id_entry.instate(["readonly"])))
                app.on_close()
            root.after(80, dismiss)
            return app

        with patch.object(execution.review_cells, "CellReview", build):
            self.assertEqual(read.main(["request", "cells", "--project", "demo",
                                        "--id", SID, "--suggest", "Tab!A1"]), 1)
        self.assertEqual(observed, [(SID, True)])
        self.reader.assert_not_called()
        self.assertEqual(self.store.history()[0][2], "見送り")

    def test_log_failure_after_save_withholds_success(self):
        self.store.update(SID, {"structure": ("許可", 0)})
        with patch.object(execution.structure, "extract", return_value=("{}", 0)), \
                patch.object(access.Store, "log", side_effect=sqlite3.OperationalError("private-detail")):
            self.assertEqual(read.main(self.request), 3)
        saved, = Path("projects/demo/data").iterdir()
        self.assertNotIn(saved.name, self.out.getvalue())
        self.assertNotIn("private-detail", self.err.getvalue())

    def test_header_uses_registered_tab_and_rechecks_before_publication(self):
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        request = ["request", "header", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        props = {"title": "Tab", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 2}}
        metadata = {"sheets": [{"properties": props}]}
        values = {"sheets": [{"properties": props, "data": [{"rowData": [
            {"values": [{"userEnteredValue": {"stringValue": "synthetic-heading"}}]}]}]}]}
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        output = Path("projects/demo/shared")
        output.mkdir()
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "見送り"}) as confirm:
            fetch.return_value = metadata
            self.assertEqual(read.main(request + ["--suggest", "Tab!C1"]), 1)
            confirm.assert_called_once()
            fetch.assert_called_once()
            fetch.side_effect = [metadata, {"sheets": [{"properties": dict(props, sheetId=9)}]}]
            self.assertEqual(read.main(request), 1)
            self.assertEqual(list(output.iterdir()), [])

            def revoke(book, params):
                if "ranges" in params:
                    self.store.update(SID, {}, headers=[])
                    return values
                return metadata

            fetch.side_effect = revoke
            self.assertEqual(read.main(request), 1)
            self.assertEqual(list(output.iterdir()), [])
            self.store.update(SID, {}, headers=[(0, 1, 1, 2)])
            fetch.side_effect = [metadata, values]
            self.assertEqual(read.main(request), 0)
            saved, = output.iterdir()
            self.assertIn("synthetic-heading", saved.read_text(encoding="utf-8"))
            self.assertIn(saved.name, self.out.getvalue())
            self.assertNotIn("synthetic-heading", self.out.getvalue() + self.err.getvalue())
            confirm.assert_called_once()

    def test_overlapping_header_ranges_are_deduplicated_for_merge(self):
        import json

        self.store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 3)])
        props = {"title": "Tab", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 3}}
        metadata = {"sheets": [{"properties": props}]}
        ab = {"sheets": [{"properties": props, "data": [{"rowData": [{"values": [
            {"userEnteredValue": {"stringValue": "h1"}},
            {"userEnteredValue": {"stringValue": "h2"}},
        ]}]}]}]}
        bc = {"sheets": [{"properties": props, "data": [{"startColumn": 1, "rowData": [{"values": [
            {"userEnteredValue": {"stringValue": "h2"}},
            {"userEnteredValue": {"stringValue": "h3"}},
        ]}]}]}]}
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        fetch.side_effect = [metadata, ab, bc]
        output = Path("projects/demo/shared")
        output.mkdir()
        code = read.main(["request", "header", "--project", "demo", "--id", SID,
                          "--suggest", "Tab!A1:B1", "--suggest", "Tab!B1:C1"])
        self.assertEqual(code, 0)
        saved, = output.iterdir()
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual([c["cell"] for c in data["cells"]], ["A1", "B1", "C1"])
