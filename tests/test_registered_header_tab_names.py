"""Registered row ranges follow the structure auto approval for tab names.

Synthetic spreadsheet only: the Google reader is mocked and every store and
project lives in the temporary workspace from OfflineProject.
"""
import json
import time
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_get import cli as read

SID = "synthetic-spreadsheet"
REQUEST = ["request", "header", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]
PROPS = {"title": "Tab", "sheetType": "GRID", "sheetId": 0,
         "gridProperties": {"rowCount": 1, "columnCount": 2}}
METADATA = {"spreadsheetId": SID, "sheets": [{"properties": PROPS}]}
VALUES = {"spreadsheetId": SID, "sheets": [{"properties": PROPS, "data": [{"rowData": [
    {"values": [{"userEnteredValue": {"stringValue": "synthetic-heading"}}]}]}]}]}


class RegisteredHeaderTabNamesTest(OfflineProject):
    def setUp(self):
        super().setUp()
        self.reader = self.enterContext(patch("spsheet_core.google.reader"))
        self.store = self.history()
        self.fetch = self.reader.return_value.http_client.fetch_sheet_metadata
        self.output = self.project / "shared"
        self.output.mkdir()

    def run_request(self):
        self.fetch.side_effect = [METADATA, VALUES]
        self.assertEqual(read.main(REQUEST), 0)
        saved, = [p for p in self.output.glob("*.json")]
        cell, = json.loads(saved.read_text(encoding="utf-8"))["cells"]
        return saved, cell

    def register(self, structure, auto):
        self.store.update(SID, {"header": ("許可", 0), "structure": structure},
                          headers=[(0, 1, 1, 2)], auto_disclosure=auto)

    def test_real_name_only_when_structure_allowed_with_full_auto(self):
        self.register(("許可", 0), "full")
        _saved, cell = self.run_request()
        self.assertEqual((cell["sheet"], cell["sheet_id"]), ("Tab", 0))
        self.assertEqual(self.store.auto_disclosure(SID), "full")

    def test_structure_expires_after_real_name_selection(self):
        from spsheet_get import execution

        expiry = int(time.time()) + 3600
        self.register(("許可", expiry), "full")
        self.fetch.side_effect = [METADATA, VALUES]
        build = execution.approved_payload

        def expire(*args, **kwargs):
            self.assertIsNone(kwargs["sheet_labels"])
            payload = build(*args, **kwargs)
            self.enterContext(patch("time.time", return_value=expiry + 1))
            return payload

        with patch.object(execution, "approved_payload", side_effect=expire) as make:
            self.assertNotEqual(read.main(REQUEST), 0)
            make.assert_called_once()
        self.assertFalse(list(self.output.glob("*.json")))

    def test_masked_when_structure_auto_is_limited(self):
        self.register(("許可", 0), "limited")
        saved, cell = self.run_request()
        self.assertEqual(cell["sheet_id"], 0)
        self.assertNotEqual(cell["sheet"], "Tab")
        self.assertNotIn('"Tab"', saved.read_text(encoding="utf-8"))

    def test_masked_when_structure_needs_review(self):
        self.register(("確認", 0), "full")
        saved, _cell = self.run_request()
        self.assertNotIn('"Tab"', saved.read_text(encoding="utf-8"))

    def test_masked_when_structure_is_forbidden(self):
        self.register(("禁止", 0), "full")
        saved, _cell = self.run_request()
        self.assertNotIn('"Tab"', saved.read_text(encoding="utf-8"))

    def test_masked_when_structure_grant_has_expired(self):
        self.register(("許可", int(time.time()) - 1), "full")
        saved, _cell = self.run_request()
        self.assertNotIn('"Tab"', saved.read_text(encoding="utf-8"))

    def test_masked_while_auto_execution_is_paused(self):
        # Pausing also turns the header grant itself into manual review, which
        # defaults to masked tab names (the structure grant is paused too).
        from spsheet_get import execution

        self.register(("許可", 0), "full")
        self.store.set_paused(True)
        with patch.object(execution, "_review_cells",
                          return_value={"ok": False, "status": "見送り"}) as review:
            self.assertEqual(read.main(REQUEST), 1)
        self.assertTrue(review.call_args.kwargs["mask_sheet_names"])
        self.assertEqual(self.store.snapshot_policy(SID).mode("structure"), "確認")

    def test_forbidden_header_never_fetches(self):
        self.store.update(SID, {"header": ("禁止", 0), "structure": ("許可", 0)},
                          headers=[(0, 1, 1, 2)], auto_disclosure="full")
        self.assertEqual(read.main(REQUEST), 1)
        self.reader.assert_not_called()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_structure_change_during_fetch_stops_publication(self):
        self.register(("許可", 0), "full")

        def flip(book, params):
            if "ranges" in params:
                self.store.update(SID, {}, auto_disclosure="limited")
                return VALUES
            return METADATA

        self.fetch.side_effect = flip
        self.assertEqual(read.main(REQUEST), 1)
        self.assertEqual(list(self.output.iterdir()), [])
