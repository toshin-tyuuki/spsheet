"""棚卸し結果の閲覧コマンドの合成試験．Googleへは接続しない．"""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from spsheet_auto import inventory, inventory_results


@contextmanager
def private_dir(folder):
    with patch.object(inventory, "default_inventory_dir", lambda: Path(folder)):
        yield Path(folder)


def result_data(**overrides):
    data = {
        "format_version": inventory.FORMAT_VERSION,
        "generated_at": "2026-12-19T01:02:03Z",
        "source": {"contentFetched": False, "incompleteSearch": False},
        "spreadsheets": [
            {"id": "sheet-a", "name": "Alpha sheet", "driveId": "drive-1",
             "modifiedTime": "2026-01-01T00:00:00Z"},
            {"id": "sheet-b", "name": "Beta sheet", "driveId": "drive-1",
             "modifiedTime": "2026-06-01T00:00:00Z"},
            {"id": "sheet-c", "name": "Gamma sheet",
             "modifiedTime": "2026-12-01T00:00:00Z"},
        ],
        "scriptFiles": [
            {"id": "script-standalone", "name": "Standalone job",
             "modifiedTime": "2025-01-01T00:00:00Z"},
        ],
        "scriptProjects": [
            {"scriptId": "script-bound", "title": "Bound job", "parentId": "sheet-a",
             "parentKind": "bound", "status": "ok",
             "executions": {"metrics": {"error": {"endpoint": "projects.getMetrics",
                                                   "httpStatus": 403}},
                            "processes": {"sampled": 0}}},
            {"scriptId": "script-missing", "title": None, "parentId": None,
             "parentKind": "unknown", "status": "failed",
             "error": {"endpoint": "projects.get", "httpStatus": 404},
             "executions": {"metrics": None, "processes": None}},
        ],
        "summary": {},
    }
    data.update(overrides)
    return data


def save(folder, name, data):
    path = Path(folder) / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class InventoryResultsTest(unittest.TestCase):
    def test_listing_shows_newest_first_and_skips_credentials(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20260101T000000Z.json", result_data(generated_at="2026-01-01T00:00:00Z"))
            save(folder, "inventory-20261219T010203Z.json", result_data())
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            Path(folder, "token.json").write_text("{}", encoding="utf-8")
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main([])
            self.assertEqual(code, 0)
            shown = stdout.getvalue()
            self.assertLess(shown.index("inventory-20261219T010203Z.json"),
                            shown.index("inventory-20260101T000000Z.json"))
            self.assertNotIn("credentials.json", shown)
            self.assertNotIn("token.json", shown)

    def test_summary_shows_drives_oldest_and_failures(self):
        text = inventory_results.summarize_result(result_data())
        self.assertIn("drive-1 2件", text)
        self.assertIn("スプレッドシート　3件", text)
        self.assertIn("Standalone job", text)
        self.assertIn("script-bound", text)
        self.assertIn("script-missing", text)
        self.assertLess(text.index("Standalone job"), text.index("Alpha sheet"))

    def test_search_matches_name_and_id_case_insensitively(self):
        data = result_data()
        by_name = inventory_results.search_result(data, "ALPHA")
        self.assertEqual([entry["id"] for entry in by_name["spreadsheets"]], ["sheet-a"])
        by_project = inventory_results.search_result(data, "script-bound")
        self.assertEqual([entry["scriptId"] for entry in by_project["scriptProjects"]],
                         ["script-bound"])
        self.assertEqual(inventory_results.search_result(data, "存在しない語")["spreadsheets"], [])

    def test_load_result_rejects_wrong_format_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            wrong = save(folder, "inventory-wrong.json", result_data(format_version=999))
            with self.assertRaises(inventory.InventoryError):
                inventory_results.load_result(wrong)
            outside = Path(folder).parent / "outside-result.json"
            outside.write_text("{}", encoding="utf-8")
            try:
                with self.assertRaises(inventory.InventoryError):
                    inventory_results.load_result(outside)
            finally:
                outside.unlink(missing_ok=True)

    def test_main_latest_and_search(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20260101T000000Z.json", result_data(generated_at="2026-01-01T00:00:00Z"))
            save(folder, "inventory-20261219T010203Z.json", result_data())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main(["--latest"])
            self.assertEqual(code, 0)
            self.assertIn("2026-12-19T01:02:03Z", stdout.getvalue())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main(["--search", "alpha"])
            self.assertEqual(code, 0)
            shown = stdout.getvalue()
            self.assertIn("sheet-a", shown)
            self.assertNotIn("sheet-b", shown)

    def test_main_empty_folder_guides_to_inventory(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory_results.main([])
            self.assertEqual(code, 1)
            self.assertIn("spsheet-auto inventory", stdout.getvalue() + stderr.getvalue())

    def test_main_rejects_file_outside_private_dir(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            outside = Path(folder).parent / "outside-result.json"
            outside.write_text(json.dumps(result_data()), encoding="utf-8")
            try:
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory_results.main([str(outside)])
            finally:
                outside.unlink(missing_ok=True)
            self.assertEqual(code, 1)

    def test_broken_result_is_reported_in_listing(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "inventory-broken.json").write_text("{broken", encoding="utf-8")
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main([])
            self.assertEqual(code, 0)
            self.assertIn("inventory-broken.json", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
