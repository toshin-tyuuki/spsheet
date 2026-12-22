"""Synthetic end-to-end and Tk tests for spsheet-read audit fixes and extensions."""

from __future__ import annotations

import argparse
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_get import (
    cell_exports,
    check,
    cli,
    execution,
    redact,
    review_cells,
    review_cells_logic,
    review_output,
    show,
    structure,
)
from spsheet_get.cell_fetch import candidates_from_response
from spsheet_get.cell_selection import (
    Candidate,
    CellRange,
    SelectionStore,
    SheetInfo,
    parse_range,
)
from spsheet_get.grid_read import GridReadSpec, validate_grid_response
from tk_support import ImmediateWorker, close_on_failure, raise_first, tk_root

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"


class CellSelectionAndGridFixesTest(unittest.TestCase):
    def test_sparse_selected_blank_survives_refetch_and_drops_when_populated(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        tile = CellRange("S", 1, 1, 20, 10)
        store.update(tile, [Candidate("S", "A1", "input", "string", "x", "x")])
        store.mark_loaded(tile)
        store.include_loaded_blanks(CellRange("S", 1, 2, 1, 2))
        self.assertEqual(store.set_selected([("S", 1, 2)], True), 1)
        self.assertTrue(store.is_selected(("S", 1, 2)))

        # Refetch confirms B1 is still blank (sparse response omits it) -> stays selected.
        dropped = store.update(tile, [Candidate("S", "A1", "input", "string", "x", "x")])
        self.assertEqual(dropped, 0)
        self.assertTrue(store.is_selected(("S", 1, 2)))

        # Refetch shows B1 now has a value -> dropped.
        dropped = store.update(
            tile,
            [
                Candidate("S", "A1", "input", "string", "x", "x"),
                Candidate("S", "B1", "input", "string", "filled", "filled"),
            ],
        )
        self.assertEqual(dropped, 1)
        self.assertFalse(store.is_selected(("S", 1, 2)))

    def test_undo_restores_loaded_sparse_blank_selection(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        tile = CellRange("S", 1, 1, 20, 10)
        store.update(tile, [])
        store.mark_loaded(tile)
        store.include_loaded_blanks(CellRange("S", 1, 1, 1, 1))
        store.set_selected([("S", 1, 1)], True)

        # Deselect blank, then simulate sparse refetch clearing _cells[("S", 1, 1)].
        store.begin_change()
        self.assertEqual(store.set_selected([("S", 1, 1)], False), 1)
        delta = store.end_change()
        self.assertIsNotNone(delta)
        store.update(tile, [])
        self.assertIsNone(store.get("S", 1, 1))

        # Undo must restore the loaded sparse blank.
        inv = store.apply_delta(delta)
        self.assertIsNotNone(inv)
        self.assertTrue(store.is_selected(("S", 1, 1)))
        self.assertEqual(store.get("S", 1, 1).value_type, "blank")

    def test_partial_tile_does_not_overwrite_full_tile_or_hide_unread_cells(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        full = CellRange("S", 1, 1, 20, 10)
        partial = CellRange("S", 1, 1, 2, 2)

        # Partial read first: tile is NOT fully loaded, so plan() still plans it.
        store.mark_loaded(partial)
        self.assertTrue(store.is_loaded("S", 1, 1))
        self.assertFalse(store.is_loaded("S", 5, 5))
        self.assertEqual(store.missing_tile_count(full, 20, 10), 1)
        self.assertEqual(store.plan(full, 20, 10), full)

        # Another disjoint partial read keeps the first partial read loaded.
        partial2 = CellRange("S", 1, 3, 2, 4)
        store.mark_loaded(partial2)
        self.assertTrue(store.is_loaded("S", 1, 1))
        self.assertTrue(store.is_loaded("S", 1, 3))

        # Full tile read followed by smaller partial read must NOT shrink coverage.
        store.mark_loaded(full)
        self.assertEqual(store.missing_tile_count(full, 20, 10), 0)
        store.mark_loaded(partial)
        self.assertTrue(store.is_loaded("S", 20, 10))
        self.assertEqual(store.missing_tile_count(full, 20, 10), 0)

    def test_uncalculated_formula_is_not_treated_as_blank(self):
        req = parse_range("'S'!A1:B1")
        resp = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": {"sheetId": 0, "title": "S", "sheetType": "GRID"},
                    "data": [
                        {
                            "startRow": 0,
                            "startColumn": 0,
                            "rowData": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"formulaValue": "=SUM(Z1:Z10)"}},
                                        {},
                                    ]
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        cands = candidates_from_response(resp, req, expected_gid=0)
        self.assertEqual(cands[0].source, "formula")
        self.assertEqual(cands[0].value_type, "uncalculated")
        self.assertFalse(cands[0].selectable)
        self.assertEqual(cands[1].value_type, "blank")

        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        store.update(req, cands)
        store.mark_loaded(req)
        issues = review_cells_logic.proposal_issues(store, (req,), {"S": (10, 10)})
        self.assertTrue(any("未計算 1 件" in line and "空欄 1 件" in line for line in issues))

    def test_missing_or_empty_data_field_is_rejected_not_treated_as_blank(self):
        spec = GridReadSpec(SID, 0, "S", (0, 0, 1, 1), ("userEnteredValue",), "e1")
        for bad_sheet in (
            {"properties": {"sheetId": 0, "title": "S", "sheetType": "GRID"}},
            {"properties": {"sheetId": 0, "title": "S", "sheetType": "GRID"}, "data": []},
        ):
            with self.subTest(bad_sheet=bad_sheet), self.assertRaisesRegex(ValueError, "invalid grid response blocks"):
                validate_grid_response(spec, {"spreadsheetId": SID, "sheets": [bad_sheet]})

    def test_out_of_bounds_cells_are_excluded_from_denial_candidates(self):
        store = SelectionStore()
        store.reset(SID, ["S"], epoch="e1", sheet_ids={"S": 0})
        areas = (CellRange("S", 1, 1, 3, 3), CellRange("Missing", 1, 1, 1, 1))
        bounds = {"S": (2, 2)}
        keys = review_cells_logic.denial_candidates(store, areas, bounds)
        self.assertEqual(keys, [("S", 1, 1), ("S", 1, 2), ("S", 2, 1), ("S", 2, 2)])

    def test_real_tk_uncalculated_detail_and_blank_undo_redo(self):
        root = tk_root()
        root.withdraw()
        self.addCleanup(root.destroy)
        sheets = [SheetInfo("S", rows=5, cols=3, id=7)]
        cands = [
            Candidate("S", "A1", "formula", "uncalculated", None, ""),
            Candidate("S", "B1", "input", "string", "val", "val"),
        ]
        app = review_cells.CellReview(root, worker=ImmediateWorker())
        self.addCleanup(app._cancel_timers)
        app._sheets_loaded(app._next_request(), SID, ("Book", sheets), None)
        app.id_text.set(SID)
        app.store.reset(SID, ["S"], epoch="1", sheet_ids={"S": 7})
        app.sheets = sheets
        app._open_sheet(sheets[0])
        box = CellRange("S", 1, 1, 5, 3)
        app.store.update(box, cands)
        app.store.mark_loaded(box)
        app.grid.refresh()

        app.on_focus_cell("S", 1, 1, app.store.get("S", 1, 1))
        self.assertIn("未計算の数式", app.detail_text.get())
        self.assertNotIn("空欄", app.detail_text.get())

        # Select blank C1, deselect, undo, redo in real Tk.
        app.range_text.set("C1")
        app.select_range_input(select=True)
        self.assertTrue(app.store.is_selected(("S", 1, 3)))
        app.select_range_input(select=False)
        self.assertFalse(app.store.is_selected(("S", 1, 3)))
        app.undo()
        self.assertTrue(app.store.is_selected(("S", 1, 3)))
        app.redo()
        self.assertFalse(app.store.is_selected(("S", 1, 3)))


class ProvenanceVerifyAndSheetIdTest(OfflineProject):
    def setUp(self):
        super().setUp()
        self.reader = self.enterContext(patch("spsheet_core.google.reader"))
        self.store = self.history()

    def _publish_provenance(self, name="prov.json"):
        store = SelectionStore()
        store.reset(SID, ["明細"], epoch="1", sheet_ids={"明細": 42})
        box = CellRange("明細", 1, 1, 1, 2)
        store.update(
            box,
            [
                Candidate("明細", "A1", "input", "string", "secret-person", "secret-person"),
                Candidate("明細", "B1", "input", "number", 100, "100"),
            ],
        )
        store.mark_loaded(box)
        store.set_selected([("明細", 1, 1), ("明細", 1, 2)], True)
        store.apply_groups({("明細", 1, 1): "氏名"})
        payload = store.payload()
        with patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, name)}):
            code = cli.main(["request", "cells", "--project", "demo", "--id", SID, "--suggest", "'明細'!A1:B1"])
        self.assertEqual(code, 0)
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate(0)
        return payload

    def test_v2_cell_provenance_and_independent_verify_for_cells_and_header(self):
        # Publish a v2 cells payload with sheet_id, observed_period, masking provenance.
        store = SelectionStore()
        store.reset(SID, ["明細"], epoch="1", sheet_ids={"明細": 42})
        box = CellRange("明細", 1, 1, 1, 2)
        store.update(
            box,
            [
                Candidate("明細", "A1", "input", "string", "secret-person", "secret-person"),
                Candidate("明細", "B1", "input", "number", 100, "100"),
            ],
        )
        store.mark_loaded(box)
        store.set_selected([("明細", 1, 1), ("明細", 1, 2)], True)
        store.apply_groups({("明細", 1, 1): "氏名"})
        payload = store.payload()
        self.assertEqual(payload["format_version"], 2)
        self.assertIn("observed_period", payload)
        self.assertTrue(payload["pseudonymized"])
        self.assertEqual(payload["cells"][0]["sheet_id"], 42)
        self.assertTrue(payload["cells"][0]["masked"])
        self.assertEqual(payload["cells"][0]["mask_group"], "氏名")
        self.assertEqual(payload["cells"][0]["original_value_type"], "string")
        self.assertNotIn("secret-person", json.dumps(payload, ensure_ascii=False))

        with patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, "prov.json")}):
            code = cli.main(["request", "cells", "--project", "demo", "--id", SID, "--suggest", "'明細'!A1:B1"])
        self.assertEqual(code, 0)
        self.reader.assert_not_called()

        # Independent verify: no Google GET, no review UI, returns verified + public_artifact_ref.
        self.out.seek(0)
        self.out.truncate(0)
        self.err.seek(0)
        self.err.truncate(0)
        with patch.object(execution, "_review_cells") as review_mock:
            code = cli.main(
                ["request", "cells", "--project", "demo", "--id", SID, "--verify", "prov.json", "--result-format=json"]
            )
        self.assertEqual(code, 0)
        review_mock.assert_not_called()
        self.reader.assert_not_called()
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(res["status"], "verified")
        self.assertEqual(res["safe_next"], "use_public_artifact_ref")
        self.assertEqual(res["public_artifact_ref"]["scope"], "cells")
        self.assertEqual(res["public_artifact_ref"]["locator"], "shared/prov.json")
        self.assertEqual(res["selected_count"], 2)

        with self.store.db:
            self.store.db.execute("UPDATE publication_intents SET state='PENDING' WHERE locator='shared/prov.json'")
        with self.assertRaises(ValueError):
            cell_exports.verify_shared(self.project, "prov.json", SID, kind=None)
        with self.store.db:
            self.store.db.execute("UPDATE publication_intents SET state='CONFIRMED' WHERE locator='shared/prov.json'")

        # Tampering fails verification.
        target = self.project / "shared" / "prov.json"
        target.write_bytes(target.read_bytes() + b"\n")
        self.out.seek(0)
        self.out.truncate(0)
        code = cli.main(
            ["request", "cells", "--project", "demo", "--id", SID, "--verify", "prov.json", "--result-format=json"]
        )
        self.assertEqual(code, 1)
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(res["status"], "rejected")
        self.assertEqual(res["stage"], "revalidate")
        self.assertEqual(res["safe_next"], "ask_human_reconcile")

    def test_legacy_v1_shared_cells_are_rejected(self):
        legacy_payload = {
            "spreadsheet_id": SID,
            "cells": [
                {
                    "sheet": "旧シート",
                    "cell": "A1",
                    "source": "input",
                    "value_type": "string",
                    "value": "old",
                    "display_value": "old",
                }
            ],
        }
        path = cell_exports.publish(self.project, legacy_payload, name="legacy.json")
        code = cli.main(
            ["request", "cells", "--project", "demo", "--id", SID, "--verify", path.name, "--result-format=json"]
        )
        self.assertEqual(code, 1)
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(res["reason"], "cells_release_mismatch")
        self.reader.assert_not_called()
        with self.assertRaisesRegex(ValueError, "invalid shape"):
            structure.parse_reviewed_cells_document(path.read_bytes(), SID)

    def test_verify_of_unshared_project_registers_nothing(self):
        # History attempts are recorded as before, but verification itself must
        # not create the release registry, pseudonym key/index or marker file.
        code = cli.main(
            ["request", "cells", "--project", "demo", "--id", SID, "--verify", "never.json", "--result-format=json"]
        )
        self.assertEqual(code, 1)
        code = cli.main(["request", "gas", "--project", "demo", "--id", SID, "--verify", "--result-format=json"])
        self.assertEqual(code, 1)
        self.reader.assert_not_called()
        self.assertFalse((self.home / "releases.sqlite").exists())
        self.assertFalse((self.project / cell_exports.PROJECT_ID_FILE).exists())

    def test_forbidden_setting_allows_verify_but_blocks_new_share(self):
        self._publish_provenance()
        self.store.update(SID, {"cells": ("禁止", 0)})
        code = cli.main(
            ["request", "cells", "--project", "demo", "--id", SID, "--verify", "prov.json", "--result-format=json"]
        )
        self.assertEqual(code, 0)
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(res["status"], "verified")
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate(0)
        with patch.object(execution, "_review_cells") as review:
            code = cli.main(
                [
                    "request",
                    "cells",
                    "--project",
                    "demo",
                    "--id",
                    SID,
                    "--suggest",
                    "'明細'!A1:B1",
                    "--result-format=json",
                ]
            )
        self.assertEqual(code, 1)
        review.assert_not_called()
        self.assertEqual([p.name for p in (self.project / "shared").iterdir()], ["prov.json"])

    def test_limited_disclosure_sheet_id_header_and_cells_never_leak_real_sheet_name(self):
        secret_title = "極秘シート_人事給与"
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(42, 1, 1, 2)])
        props = {
            "title": secret_title,
            "sheetType": "GRID",
            "sheetId": 42,
            "gridProperties": {"rowCount": 5, "columnCount": 3},
        }
        metadata = {"spreadsheetId": SID, "properties": {"title": "極秘ブック"}, "sheets": [{"properties": props}]}
        values = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": props,
                    "data": [
                        {
                            "startRow": 0,
                            "startColumn": 0,
                            "rowData": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"stringValue": "項目A"}},
                                        {"userEnteredValue": {"stringValue": "項目B"}},
                                    ]
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        fetch.side_effect = [metadata, values]

        # 1) request header with sheet_id:42!A1:B1 only (no real tab name in request).
        code = cli.main(
            [
                "request",
                "header",
                "--project",
                "demo",
                "--id",
                SID,
                "--suggest",
                "sheet_id:42!A1:B1",
                "--result-format=json",
            ]
        )
        self.assertEqual(code, 0)
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(res["status"], "artifact_released")
        self.assertEqual(res["selected_count"], 2)
        self.assertEqual(res["unselected_count"], 0)
        self.assertNotIn(secret_title, self.out.getvalue() + self.err.getvalue())

        header_file = self.project / res["public_artifact_ref"]["locator"]
        header_doc = json.loads(header_file.read_text(encoding="utf-8"))
        self.assertNotIn(secret_title, header_file.read_text(encoding="utf-8"))
        self.assertEqual(header_doc["format_version"], 2)
        self.assertEqual(header_doc["cells"][0]["sheet_id"], 42)
        self.assertTrue(header_doc["cells"][0]["sheet"].startswith("シート_"))

        # 2) Independent verify on the header file succeeds without Google call.
        self.out.seek(0)
        self.out.truncate(0)
        fetch.reset_mock()
        code = cli.main(
            [
                "request",
                "header",
                "--project",
                "demo",
                "--id",
                SID,
                "--verify",
                header_file.name,
                "--result-format=json",
            ]
        )
        self.assertEqual(code, 0)
        fetch.assert_not_called()
        vres = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(vres["status"], "verified")

        # 3) Real Tk CellReview with sheet_id:42!A1:B1 under limited disclosure.
        fetch.side_effect = [metadata, values]
        original = review_cells.CellReview
        errors = []

        def drive(root, **kwargs):
            app = original(root, **kwargs)
            close_on_failure(root, errors)

            def step():
                if not app.sheets or not app.store.is_loaded(secret_title, 1, 1):
                    root.after(25, step)  # close_on_failure bounds the wait
                    return
                app.approve_suggestion()
                with patch.object(app, "confirm_values", return_value="share"):
                    app.save()

            root.after(25, step)
            return app

        self.out.seek(0)
        self.out.truncate(0)
        self.err.seek(0)
        self.err.truncate(0)
        try:
            with patch.object(review_cells, "CellReview", drive):
                code = cli.main(
                    [
                        "request",
                        "cells",
                        "--project",
                        "demo",
                        "--id",
                        SID,
                        "--suggest",
                        "sheet_id:42!A1:B1",
                        "--result-format=json",
                    ]
                )
        finally:
            raise_first(errors)
        self.assertEqual(code, 0)
        self.assertNotIn(secret_title, self.out.getvalue() + self.err.getvalue())
        cres = json.loads(self.out.getvalue().strip().splitlines()[-1])
        self.assertEqual(cres["selected_count"], 2)
        self.assertEqual(cres["unselected_count"], 0)
        cells_file = self.project / cres["public_artifact_ref"]["locator"]
        self.assertNotIn(secret_title, cells_file.read_text(encoding="utf-8"))
        cells_doc = json.loads(cells_file.read_text(encoding="utf-8"))
        self.assertEqual(cells_doc["cells"][0]["sheet"], header_doc["cells"][0]["sheet"])
        self.assertEqual(cells_doc["cells"][0]["sheet_id"], 42)

    def _limited_header_mocks(self, secret_title):
        props = {
            "title": secret_title,
            "sheetType": "GRID",
            "sheetId": 42,
            "gridProperties": {"rowCount": 5, "columnCount": 3},
        }
        metadata = {"spreadsheetId": SID, "properties": {"title": "極秘ブック"}, "sheets": [{"properties": props}]}
        values = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": props,
                    "data": [
                        {
                            "startRow": 0,
                            "startColumn": 0,
                            "rowData": [
                                {
                                    "values": [
                                        {"userEnteredValue": {"stringValue": "項目A"}},
                                        {"userEnteredValue": {"stringValue": "項目B"}},
                                    ]
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        return metadata, values

    def test_automatic_header_share_persists_sheet_pseudonym_index(self):
        secret_title = "極秘シート_人事給与"
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(42, 1, 1, 2)])
        self.reader.return_value.http_client.fetch_sheet_metadata.side_effect = list(
            self._limited_header_mocks(secret_title)
        )
        code = cli.main(
            [
                "request",
                "header",
                "--project",
                "demo",
                "--id",
                SID,
                "--suggest",
                "sheet_id:42!A1:B1",
                "--result-format=json",
            ]
        )
        self.assertEqual(code, 0)
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        header_doc = json.loads((self.project / res["public_artifact_ref"]["locator"]).read_text(encoding="utf-8"))
        # A fresh read-only load (another process) resolves the same label from the saved index.
        fresh = cell_exports.project_pseudonyms(self.project, create=False)
        self.assertEqual(fresh.sheet(SID, secret_title), header_doc["cells"][0]["sheet"])
        self.assertFalse(fresh.sheet(SID, secret_title).startswith("〈未解決シート_"))

    def test_manual_share_persists_sheet_pseudonym_index(self):
        probe = tk_root()  # SkipTest when Tk is unavailable
        probe.destroy()
        secret_title = "極秘シート_人事給与"
        self.store.update(SID, {"header": ("許可", 0)}, headers=[(42, 1, 1, 2)])
        fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        fetch.side_effect = list(self._limited_header_mocks(secret_title))
        original = review_cells.CellReview
        errors = []

        def drive(root, **kwargs):
            app = original(root, **kwargs)
            close_on_failure(root, errors)

            def step():
                if not app.sheets or not app.store.is_loaded(secret_title, 1, 1):
                    root.after(25, step)  # close_on_failure bounds the wait
                    return
                app.approve_suggestion()
                with patch.object(app, "confirm_values", return_value="share"):
                    app.save()

            root.after(25, step)
            return app

        try:
            with patch.object(review_cells, "CellReview", drive):
                code = cli.main(
                    [
                        "request",
                        "cells",
                        "--project",
                        "demo",
                        "--id",
                        SID,
                        "--suggest",
                        "sheet_id:42!A1:B1",
                        "--result-format=json",
                    ]
                )
        finally:
            raise_first(errors)
        self.assertEqual(code, 0)
        res = json.loads(self.out.getvalue().strip().splitlines()[-1])
        cells_doc = json.loads((self.project / res["public_artifact_ref"]["locator"]).read_text(encoding="utf-8"))
        fresh = cell_exports.project_pseudonyms(self.project, create=False)
        self.assertEqual(fresh.sheet(SID, secret_title), cells_doc["cells"][0]["sheet"])
        self.assertFalse(fresh.sheet(SID, secret_title).startswith("〈未解決シート_"))


class RichStructureShowAndFormatFilterTest(unittest.TestCase):
    def _rich_http(self):
        meta = {
            "spreadsheetId": SID,
            "properties": {
                "title": "極秘台帳",
                "locale": "ja_JP",
                "timeZone": "Asia/Tokyo",
                "autoRecalc": "ON_CHANGE",
                "defaultFormat": {
                    "textFormat": {"fontFamily": "Noto Sans JP", "fontSize": 10},
                    "numberFormat": {"type": "NUMBER", "pattern": '#,##0"秘密通貨"'},
                },
                "spreadsheetTheme": {
                    "primaryFontFamily": "Noto Sans JP",
                    "themeColors": [{"colorType": "ACCENT1", "color": {"rgbColor": {"red": 0.2}}}],
                },
            },
            "namedRanges": [
                {
                    "namedRangeId": "nr-100",
                    "name": "秘密範囲名",
                    "range": {
                        "sheetId": 10,
                        "startRowIndex": 0,
                        "endRowIndex": 2,
                        "startColumnIndex": 0,
                        "endColumnIndex": 2,
                    },
                },
            ],
            "sheets": [
                {
                    "properties": {
                        "sheetId": 10,
                        "title": "明細タブ",
                        "sheetType": "GRID",
                        "gridProperties": {"rowCount": 4, "columnCount": 3, "frozenRowCount": 1, "hideGridlines": True},
                    },
                    "merges": [
                        {
                            "sheetId": 10,
                            "startRowIndex": 0,
                            "endRowIndex": 1,
                            "startColumnIndex": 0,
                            "endColumnIndex": 3,
                        }
                    ],
                    "protectedRanges": [
                        {
                            "protectedRangeId": 501,
                            "range": {
                                "sheetId": 10,
                                "startRowIndex": 0,
                                "endRowIndex": 1,
                                "startColumnIndex": 0,
                                "endColumnIndex": 3,
                            },
                            "warningOnly": True,
                            "description": "秘密の保護メモ_alice@example.com",
                        }
                    ],
                    "basicFilter": {
                        "range": {
                            "sheetId": 10,
                            "startRowIndex": 0,
                            "endRowIndex": 4,
                            "startColumnIndex": 0,
                            "endColumnIndex": 3,
                        },
                        "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}],
                        "filterSpecs": [{"columnIndex": 1, "filterCriteria": {"condition": {"type": "NOT_BLANK"}}}],
                    },
                    "filterViews": [
                        {
                            "filterViewId": 801,
                            "title": "秘密フィルタ名",
                            "range": {
                                "sheetId": 10,
                                "startRowIndex": 0,
                                "endRowIndex": 4,
                                "startColumnIndex": 0,
                                "endColumnIndex": 3,
                            },
                        }
                    ],
                    "tables": [
                        {
                            "tableId": "tbl-1",
                            "name": "秘密表名",
                            "range": {
                                "sheetId": 10,
                                "startRowIndex": 0,
                                "endRowIndex": 4,
                                "startColumnIndex": 0,
                                "endColumnIndex": 2,
                            },
                            "columnProperties": [{"columnIndex": 0, "columnName": "秘密列名", "columnType": "TEXT"}],
                        }
                    ],
                    "rowGroups": [
                        {
                            "range": {"sheetId": 10, "dimension": "ROWS", "startIndex": 1, "endIndex": 3},
                            "depth": 1,
                            "collapsed": True,
                        }
                    ],
                    "columnGroups": [
                        {"range": {"sheetId": 10, "dimension": "COLUMNS", "startIndex": 1, "endIndex": 2}, "depth": 1}
                    ],
                    "conditionalFormats": [],
                }
            ],
        }
        fmt1 = {"textFormat": {"bold": True}}
        fmt2 = {"textFormat": {"italic": True}}

        class RichHTTP:
            def __init__(self):
                self.calls = []

            def fetch_sheet_metadata(self, spreadsheet_id, params):
                self.calls.append(params)
                fields = params["fields"]
                if fields == structure.META_FIELDS:
                    return meta
                if fields == structure.FORMAT_FIELDS:
                    return {
                        "spreadsheetId": spreadsheet_id,
                        "sheets": [
                            {
                                "properties": {"sheetId": 10, "title": "明細タブ", "sheetType": "GRID"},
                                "data": [
                                    {
                                        "startRow": 0,
                                        "startColumn": 0,
                                        "rowData": [{"values": [{"userEnteredFormat": fmt1}]}],
                                    }
                                ],
                            }
                        ],
                    }
                row_data = [
                    {"values": [{"userEnteredValue": {"formulaValue": "=1+1"}, "userEnteredFormat": fmt1}]},
                    {"values": [{"userEnteredFormat": fmt2}]},
                ]
                return {
                    "spreadsheetId": spreadsheet_id,
                    "sheets": [
                        {
                            "properties": {"sheetId": 10, "title": "明細タブ", "sheetType": "GRID"},
                            "data": [
                                {
                                    "startRow": 0,
                                    "startColumn": 0,
                                    "rowMetadata": [{"pixelSize": 30}, {"hiddenByUser": True}, {"hiddenByUser": True}],
                                    "columnMetadata": [{"pixelSize": 120}, {"hiddenByFilter": True}],
                                    "rowData": row_data,
                                }
                            ],
                        }
                    ],
                }

        return RichHTTP()

    def test_rich_structure_limited_redaction_check_review_output_and_show(self):
        self.assertNotIn("editors", structure.META_FIELDS)
        self.assertNotIn("hiddenValues", structure.META_FIELDS)
        self.assertNotIn("link", structure.META_FIELDS)

        http = self._rich_http()
        client = type("Client", (), {"http_client": http})()
        args = argparse.Namespace(
            spreadsheet_id=SID,
            header=[],
            follow_id=[],
            chunk_rows=None,
            mask_ids=False,
            include_setting_values=False,
            disclosure="full",
            no_formats=False,
            format_range=[],
        )
        full_text, _ = structure.extract(client, args)
        full_doc = json.loads(full_text)
        self.assertFalse(check.reasons_not_default(full_doc))
        report = review_output.collect(full_doc)
        self.assertEqual(report.unknown, [])
        rendered_review = review_output.render(report)
        self.assertIn("alice@example.com", rendered_review)
        self.assertIn("秘密フィルタ名", rendered_review)
        self.assertIn("秘密表名", rendered_review)
        self.assertIn("秘密列名", rendered_review)

        # Limited redaction drops all secret text while keeping IDs and structural metadata.
        limited_doc = redact.limited(full_doc)
        self.assertFalse(check.reasons_not_default(limited_doc))
        limited_str = json.dumps(limited_doc, ensure_ascii=False)
        for canary in (
            "極秘台帳",
            "明細タブ",
            "秘密範囲名",
            "秘密通貨",
            "alice@example.com",
            "秘密フィルタ名",
            "秘密表名",
            "秘密列名",
        ):
            self.assertNotIn(canary, limited_str)
        book = limited_doc["spreadsheets"][0]
        self.assertEqual(book["overview"][0]["sheet_id"], 10)
        self.assertEqual(book["named_ranges"][0]["namedRangeId"], "nr-100")
        sheet = book["sheets"][0]
        self.assertTrue(sheet["merges"])
        self.assertTrue(sheet["protected_ranges"])
        self.assertIn("basic_filter", sheet)
        self.assertTrue(sheet["filter_views"])
        self.assertTrue(sheet["tables"])
        self.assertTrue(sheet["row_groups"])
        self.assertTrue(sheet["column_groups"])
        self.assertEqual(sheet["row_metadata"]["hidden_by_user"], ["2:3"])
        self.assertEqual(sheet["column_metadata"]["hidden_by_filter"], ["B"])

        # show outputs sheet_id, namedRangeId, and new sections cleanly.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "s.json"
            path.write_text(json.dumps(limited_doc, ensure_ascii=False), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(show.main([str(path)]), 0)
            self.assertIn("sheet_id=10", out.getvalue())
            self.assertIn("namedRangeId=nr-100", out.getvalue())

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(show.main([str(path), "--json"]), 0)
            summary = json.loads(out.getvalue())
            self.assertEqual(summary["overview"][0]["sheet_id"], 10)
            self.assertEqual(summary["named_ranges"][0]["namedRangeId"], "nr-100")

            sheet_name = sheet["name"]
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(show.main([str(path), "--sheet", sheet_name]), 0)
            for heading in (
                "sheet_id=10",
                "## 結合セル",
                "## 保護範囲",
                "## 基本フィルタ",
                "## フィルタ表示",
                "## 表",
                "## 行グループ",
                "## 列グループ",
                "## 行情報",
                "## 列情報",
            ):
                self.assertIn(heading, out.getvalue())

    def test_format_range_and_no_formats_filter_format_fetching(self):
        # 1) --no-formats uses GRID_FIELDS_NO_FORMAT and emits no cell_formats.
        http = self._rich_http()
        client = type("Client", (), {"http_client": http})()
        args = argparse.Namespace(
            spreadsheet_id=SID,
            header=[],
            follow_id=[],
            chunk_rows=None,
            mask_ids=False,
            include_setting_values=False,
            disclosure="full",
            no_formats=True,
            format_range=[],
        )
        doc = json.loads(structure.extract(client, args)[0])
        self.assertEqual(doc["spreadsheets"][0]["sheets"][0]["format_ranges"], [])
        self.assertNotIn("cell_formats", doc["spreadsheets"][0]["sheets"][0])
        self.assertTrue(any(c["fields"] == structure.GRID_FIELDS_NO_FORMAT for c in http.calls))
        self.assertFalse(any(c["fields"] == structure.GRID_FIELDS for c in http.calls))

        # 2) --format-range sheet_id:10!A1:A1 fetches formats only for that range.
        http2 = self._rich_http()
        client2 = type("Client", (), {"http_client": http2})()
        args2 = argparse.Namespace(
            spreadsheet_id=SID,
            header=[],
            follow_id=[],
            chunk_rows=None,
            mask_ids=False,
            include_setting_values=False,
            disclosure="full",
            no_formats=False,
            format_range=["sheet_id:10!A1:A1"],
        )
        doc2 = json.loads(structure.extract(client2, args2)[0])
        self.assertEqual(doc2["spreadsheets"][0]["sheets"][0]["format_ranges"], ["A1:A1"])
        self.assertEqual(
            doc2["spreadsheets"][0]["sheets"][0]["cell_formats"],
            [{"format": {"textFormat": {"bold": True}}, "ranges": ["A1"]}],
        )
        self.assertTrue(
            any(c["fields"] == structure.FORMAT_FIELDS and c["ranges"] == "'明細タブ'!A1:A1" for c in http2.calls)
        )
        self.assertFalse(any(c["fields"] == structure.GRID_FIELDS for c in http2.calls))


if __name__ == "__main__":
    unittest.main()
