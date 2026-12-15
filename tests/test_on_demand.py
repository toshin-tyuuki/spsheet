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
from spsheet_get import execution, review_cells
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
        def deny(*_, **__):
            self.store.update(SID, {"structure": ("禁止", 0)})
            return {"disclosure": "limited", "update_limit": None, "grant": None, "auto_disclosure": None, "title": ""}

        with patch.object(execution, "_choose_structure_disclosure", side_effect=deny):
            self.assertEqual(read.main(self.request), 1)
        self.reader.assert_not_called()

    def test_downgrade_during_fetch_discards_full_output(self):
        self.store.update(SID, {"structure": ("許可", 0)}, disclosure="full", auto_disclosure="full")

        def downgrade(_client, args, _reviewed, *, titles):
            self.assertEqual(args.disclosure, "full")
            self.store.update(SID, {}, disclosure="limited")
            return "private-canary", 0

        with patch.object(execution.structure, "extract", side_effect=downgrade) as extract:
            self.assertEqual(read.main(self.request), 1)
            extract.assert_called_once()
        self.assertEqual(self.store.disclosure(SID), "limited")
        self.assertEqual(self.store.history()[0][2], "取得中止")
        self.assertNotIn("private-canary", self.out.getvalue() + self.err.getvalue())
        self.assertFalse(list(Path("projects/demo/data").iterdir()))

    def test_local_save_and_revocation_never_publish_a_file_name(self):
        request = ["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
        with patch.object(execution, "_review_cells", return_value={"ok": False, "status": "保存のみ"}):
            self.assertEqual(read.main(request), 1)
        self.assertEqual(self.store.history()[0][2], "保存のみ")

        def revoke(_args, **_):
            self.store.update(SID, {"cells": ("禁止", 0)})
            return {"ok": True, "release": ({"spreadsheet_id": SID, "cells": []}, "private.json")}

        with patch.object(execution, "_review_cells", side_effect=revoke):
            self.assertEqual(read.main(request), 1)
        self.assertNotIn("private.json", self.out.getvalue() + self.err.getvalue())

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_dismissing_cell_request_auto_loads_without_sharing(self):
        import tkinter as tk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        self.reader.return_value.http_client.fetch_sheet_metadata.return_value = {
            "properties": {"title": "合成シート"},
            "sheets": [{"properties": {"sheetId": 0, "title": "Tab", "sheetType": "GRID",
                                       "gridProperties": {"rowCount": 5, "columnCount": 3}}}],
        }
        # A pre-existing interpreter must not capture the request's entry variables.
        other = tk.Tk()
        other.withdraw()
        self.addCleanup(other.destroy)
        original = review_cells.CellReview
        observed = []

        def build(root, **kwargs):
            app = original(root, **kwargs)
            def dismiss():
                observed.append((app.id_entry.get(), app.id_entry.instate(["readonly"]), len(app.sheets)))
                app.on_close()
            root.after(150, dismiss)
            return app

        with patch.object(review_cells, "CellReview", build):
            self.assertEqual(read.main(["request", "cells", "--project", "demo",
                                        "--id", SID, "--suggest", "Tab!A1"]), 1)
        self.assertEqual(observed[0][:2], (SID, True))
        self.reader.assert_called()
        self.assertEqual(self.store.history()[0][2], "見送り")
        self.assertFalse(list(Path("projects/demo/shared").iterdir()) if Path("projects/demo/shared").exists() else [])

    def test_limited_read_never_locks_out_full_disclosure(self):
        # 1. Start at default limit ("limited"), read as limited.
        seen = []

        def fake_extract(_client, args, _reviewed, titles=None):
            seen.append(args.disclosure)
            if titles is not None:
                titles[args.spreadsheet_id] = "合成ブック"
            return "{}", 0

        with patch.object(execution.structure, "extract", side_effect=fake_extract):
            with patch.object(execution, "_choose_structure_disclosure", return_value={
                "disclosure": "limited", "update_limit": None, "grant": None,
                "auto_disclosure": None, "title": "",
            }):
                self.assertEqual(read.main(self.request), 0)
            self.assertEqual(self.store.disclosure(SID), "limited")
            self.assertEqual(self.store.book_title(SID), "合成ブック")

            # 2. Switch to full from the confirmation dialog and raise the stored limit.
            with patch.object(execution, "_choose_structure_disclosure", return_value={
                "disclosure": "full", "update_limit": "full", "grant": None,
                "auto_disclosure": None, "title": "合成ブック",
            }):
                self.assertEqual(read.main(self.request), 0)
            self.assertEqual(self.store.disclosure(SID), "full")

            # 3. Do a one-off limited read without lowering the limit: limit stays "full".
            with patch.object(execution, "_choose_structure_disclosure", return_value={
                "disclosure": "limited", "update_limit": None, "grant": None,
                "auto_disclosure": None, "title": "",
            }):
                self.assertEqual(read.main(self.request), 0)
            self.assertEqual(self.store.disclosure(SID), "full")

            # 4. Can still read as full again immediately.
            with patch.object(execution, "_choose_structure_disclosure", return_value={
                "disclosure": "full", "update_limit": None, "grant": None,
                "auto_disclosure": None, "title": "",
            }):
                self.assertEqual(read.main(self.request), 0)
        self.assertEqual(seen, ["limited", "full", "limited", "full"])

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_structure_dialog_full_choice_is_one_time_by_default(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")

        def widgets(w):
            yield w
            for c in w.winfo_children():
                yield from widgets(c)

        def drive(root):
            root.update()
            radios = [w for w in widgets(root) if isinstance(w, ttk.Radiobutton)]
            # Both limited and full choices must be shown even when stored limit is limited.
            values = [r.cget("value") for r in radios]
            self.assertIn("limited", values)
            self.assertIn("full", values)
            next(r for r in radios if r.cget("value") == "full").invoke()
            root.update()
            next(w for w in widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == "この範囲で取得").invoke()

        with patch.object(tk.Tk, "mainloop", drive):
            result = execution._choose_structure_disclosure(
                "demo", SID, "limited", title="合成台帳", allow_manage=True, auto_fetch_title=False,
            )
        self.assertIsInstance(result, dict)
        self.assertEqual(result["disclosure"], "full")
        self.assertIsNone(result["update_limit"])

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_structure_dialog_saving_full_limit_requires_explicit_checkbox(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")

        def widgets(w):
            yield w
            for c in w.winfo_children():
                yield from widgets(c)

        def drive(root):
            root.update()
            radios = [w for w in widgets(root) if isinstance(w, ttk.Radiobutton)]
            next(r for r in radios if r.cget("value") == "full").invoke()
            root.update()
            checks = [w for w in widgets(root) if isinstance(w, ttk.Checkbutton)]
            self.assertFalse(checks[0].instate(["selected"]))
            checks[0].invoke()
            next(w for w in widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == "この範囲で取得").invoke()

        with patch.object(tk.Tk, "mainloop", drive):
            result = execution._choose_structure_disclosure(
                "demo", SID, "limited", title="合成台帳", allow_manage=True, auto_fetch_title=False,
            )
        self.assertEqual(result["disclosure"], "full")
        self.assertEqual(result["update_limit"], "full")

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_structure_dialog_one_time_full_with_auto_grant_keeps_limited_default(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")

        def widgets(w):
            yield w
            for c in w.winfo_children():
                yield from widgets(c)

        def drive(root):
            root.update()
            radios = [w for w in widgets(root) if isinstance(w, ttk.Radiobutton)]
            next(r for r in radios if r.cget("value") == "full").invoke()
            root.update()
            # Enable future auto-allow -> auto default must remain clamped to limited.
            next(r for r in radios if r.cget("value") == "allow").invoke()
            root.update()
            next(w for w in widgets(root) if isinstance(w, ttk.Button) and w.cget("text") == "この範囲で取得").invoke()

        with patch.object(tk.Tk, "mainloop", drive):
            result = execution._choose_structure_disclosure(
                "demo", SID, "limited", title="合成台帳", allow_manage=True, auto_fetch_title=False,
            )
        self.assertEqual(result["disclosure"], "full")
        self.assertIsNone(result["update_limit"])
        self.assertEqual(result["grant"][0], "許可")
        self.assertEqual(result["auto_disclosure"], "limited")

    def test_concurrent_downgrade_aborts_even_when_started_with_stored_full(self):
        self.store.update(SID, {}, disclosure="full")

        def downgrade_during_confirm(*_args, **_kwargs):
            self.store.update(SID, {}, disclosure="limited")
            return {"disclosure": "full", "update_limit": None, "grant": None,
                    "auto_disclosure": None, "title": ""}

        with patch.object(execution, "_choose_structure_disclosure", side_effect=downgrade_during_confirm), \
                patch.object(execution.structure, "extract", return_value=("{}", 0)) as extract:
            self.assertEqual(read.main(self.request), 1)
        extract.assert_not_called()
        self.assertEqual(list(Path("projects/demo/data").iterdir()), [])

    def test_deferred_auto_grant_is_not_saved_when_structure_fetch_fails(self):
        decision = {
            "disclosure": "limited",
            "update_limit": None,
            "grant": ("許可", 0),
            "auto_disclosure": "limited",
            "title": "",
        }
        with patch.object(execution, "_choose_structure_disclosure", return_value=decision), \
                patch.object(execution.structure, "extract", side_effect=RuntimeError("synthetic-api-error")):
            self.assertEqual(read.main(self.request), 1)
        self.assertEqual(self.store.mode(SID, "structure"), "確認")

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
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 2}}
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": props}]}
        values = {"spreadsheetId": SID, "sheets": [{"properties": props, "data": [{"rowData": [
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
        props = {"title": "Tab", "sheetType": "GRID", "sheetId": 0, "gridProperties": {"rowCount": 1, "columnCount": 3}}
        metadata = {"spreadsheetId": SID, "sheets": [{"properties": props}]}
        ab = {"spreadsheetId": SID, "sheets": [{"properties": props, "data": [{"rowData": [{"values": [
            {"userEnteredValue": {"stringValue": "h1"}},
            {"userEnteredValue": {"stringValue": "h2"}},
        ]}]}]}]}
        bc = {"spreadsheetId": SID, "sheets": [{"properties": props, "data": [{"startColumn": 1, "rowData": [{"values": [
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
