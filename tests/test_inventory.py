"""棚卸しコマンドの合成モック試験．Googleへは接続しない．"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import as_person  # noqa: F401
from spsheet_auto import inventory


@contextmanager
def private_dir(folder):
    with patch.object(inventory, "default_inventory_dir", lambda: Path(folder)):
        yield Path(folder)


SHEET_A = {
    "id": "sheet-a",
    "name": "Alpha sheet",
    "mimeType": inventory.SPREADSHEET_MIME,
    "parents": ["folder-1"],
    "createdTime": "2026-01-01T00:00:00Z",
    "modifiedTime": "2026-02-01T00:00:00Z",
    "trashed": False,
}
SHEET_B = {
    "id": "sheet-b",
    "name": "Beta sheet",
    "mimeType": inventory.SPREADSHEET_MIME,
    "parents": [],
    "driveId": "drive-1",
    "createdTime": "2026-01-02T00:00:00Z",
    "modifiedTime": "2026-02-02T00:00:00Z",
}
STANDALONE_FILE = {
    "id": "script-standalone",
    "name": "Standalone job",
    "mimeType": inventory.SCRIPT_MIME,
    "parents": ["folder-2"],
}
ORPHAN_FILE = {"id": "script-orphan", "name": "Orphan job", "mimeType": inventory.SCRIPT_MIME, "parents": []}
FORM_A = {
    "id": "form-a",
    "name": "Alpha form",
    "mimeType": inventory.FORM_MIME,
    "parents": ["folder-3"],
    "createdTime": "2026-01-03T00:00:00Z",
    "modifiedTime": "2026-02-03T00:00:00Z",
    "trashed": False,
}
FORM_B = {
    "id": "form-b",
    "name": "Beta form",
    "mimeType": inventory.FORM_MIME,
    "parents": [],
    "modifiedTime": "2026-02-04T00:00:00Z",
}
NOW = datetime(2026, 12, 19, 1, 2, 3, tzinfo=timezone.utc)


class FakeTransport:
    def __init__(self, *, incomplete_search=False):
        self.calls = []
        self.incomplete_search = incomplete_search

    def get_json(self, url, params):
        self.calls.append((url, dict(params)))
        if url.endswith("/drive/v3/files"):
            if inventory.SPREADSHEET_MIME in params["q"]:
                if "pageToken" not in params:
                    return {
                        "files": [SHEET_B, {"id": "broken", "mimeType": "text/plain"}],
                        "nextPageToken": "sheets-2",
                        "incompleteSearch": self.incomplete_search,
                    }
                return {"files": [dict(SHEET_B, name="Beta duplicate"), SHEET_A]}
            if inventory.FORM_MIME in params["q"]:
                return {"files": [FORM_B, FORM_A]}
            return {"files": [ORPHAN_FILE, STANDALONE_FILE]}
        if "processes:listScriptProcesses" in url:
            if params["scriptId"] == "script-bound":
                return {
                    "nextPageToken": "more",
                    "processes": [
                        {
                            "processStatus": "COMPLETED",
                            "processType": "TIME_DRIVEN",
                            "startTime": "2026-12-18T00:00:00Z",
                            "functionName": "synthetic",
                        },
                        {"processStatus": "FAILED", "processType": "EDITOR", "startTime": "2026-12-19T00:00:00Z"},
                    ],
                }
            return {"processes": []}
        if url.endswith("/metrics"):
            script_id = url.split("/projects/")[1].split("/")[0]
            if script_id == "script-bound":
                return {
                    "totalExecutions": [
                        {"value": "3", "endTime": "2026-12-19T00:00:00Z"},
                        {"value": 2, "endTime": "2026-12-18T00:00:00Z"},
                        {"value": "bad"},
                    ],
                    "failedExecutions": [{"value": "1"}],
                    "activeUsers": [{"value": "2"}, {"value": "1"}],
                }
            raise inventory.InventoryError("synthetic", 403)
        script_id = url.rsplit("/projects/", 1)[1]
        if script_id == "script-bound":
            return {
                "scriptId": script_id,
                "title": "Bound job",
                "parentId": "sheet-a",
                "createTime": "2026-01-01T00:00:00Z",
                "updateTime": "2026-03-01T00:00:00Z",
                "creator": {"email": "synthetic@example.invalid"},
            }
        if script_id == "script-standalone":
            return {"scriptId": script_id, "title": "Standalone job"}
        if script_id == "script-form-bound":
            return {"scriptId": script_id, "title": "Form bound job", "parentId": "form-a"}
        if script_id == "script-bound-outside":
            return {"scriptId": script_id, "title": "Outside bound job", "parentId": "outside-1"}
        raise inventory.InventoryError("synthetic", 404)


class InventoryTest(unittest.TestCase):
    def test_drive_listing_includes_shared_drives_and_deduplicates(self):
        transport = FakeTransport()
        result = inventory.collect_inventory(
            transport, ["script-bound", "script-standalone", "script-missing"], now=NOW
        )
        self.assertEqual([entry["id"] for entry in result["spreadsheets"]], ["sheet-a", "sheet-b"])
        self.assertEqual(result["spreadsheets"][1]["driveId"], "drive-1")
        drive_calls = [params for url, params in transport.calls if url.endswith("/files")]
        self.assertEqual(len(drive_calls), 3)
        for params in drive_calls:
            self.assertEqual(params["corpora"], "allDrives")
            self.assertEqual(params["includeItemsFromAllDrives"], "true")
            self.assertEqual(params["supportsAllDrives"], "true")
            self.assertIn("incompleteSearch", params["fields"])
        self.assertEqual(drive_calls[1]["pageToken"], "sheets-2")
        self.assertEqual(result["summary"]["duplicate_drive_entries"], 1)
        self.assertEqual(result["summary"]["skipped_drive_entries"], 1)
        self.assertFalse(result["summary"]["incomplete_search"])
        self.assertFalse(result["source"]["incompleteSearch"])

    def test_incomplete_search_is_marked_and_fails_main(self):
        transport = FakeTransport(incomplete_search=True)
        result = inventory.collect_inventory(transport, [], now=NOW)
        self.assertTrue(result["summary"]["incomplete_search"])
        self.assertTrue(result["source"]["incompleteSearch"])
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: FakeTransport(incomplete_search=True),
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertIn("未完了", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(saved["summary"]["incomplete_search"])

    def test_main_metrics_failure_saves_partially_and_exits_1(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--script-id", "script-standalone", "--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: FakeTransport(),
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertIn("実行状況の一部", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["execution_metric_failures"], 1)
            self.assertEqual(saved["summary"]["execution_process_failures"], 0)
            standalone = saved["scriptProjects"][0]
            self.assertEqual(
                standalone["executions"]["metrics"], {"error": {"endpoint": "projects.getMetrics", "httpStatus": 403}}
            )
            self.assertEqual(standalone["executions"]["processes"]["sampled"], 0)

    def test_main_processes_failure_saves_partially_and_exits_1(self):
        class ProcessesFailureTransport(FakeTransport):
            def get_json(self, url, params):
                if "processes:listScriptProcesses" in url:
                    raise inventory.InventoryError("synthetic", 503)
                return super().get_json(url, params)

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--script-id", "script-bound", "--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: ProcessesFailureTransport(),
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertIn("実行状況の一部", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["execution_metric_failures"], 0)
            self.assertEqual(saved["summary"]["execution_process_failures"], 1)
            bound = saved["scriptProjects"][0]
            self.assertEqual(bound["executions"]["metrics"]["totalExecutions"], 5)
            self.assertEqual(
                bound["executions"]["processes"],
                {"error": {"endpoint": "processes.listScriptProcesses", "httpStatus": 503}},
            )

    def test_main_without_executions_succeeds_without_execution_calls(self):
        transport = FakeTransport()
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--script-id", "script-standalone", "--without-executions", "--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: transport,
                    now=NOW,
                )
            self.assertEqual(code, 0)
            self.assertNotIn("実行状況の一部", stderr.getvalue())
            self.assertFalse(any("metrics" in url or "processes" in url for url, _ in transport.calls))
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["execution_metric_failures"], 0)
            self.assertEqual(saved["summary"]["execution_process_failures"], 0)
            self.assertEqual(saved["scriptProjects"][0]["executions"], {"metrics": None, "processes": None})

    def test_detection_never_fetches_content(self):
        transport = FakeTransport()
        result = inventory.collect_inventory(transport, ["script-bound"], now=NOW)
        self.assertFalse(result["source"]["contentFetched"])
        for url, _ in transport.calls:
            self.assertNotIn("getContent", url)
            self.assertNotIn("spreadsheets/", url)
            self.assertNotIn("values", url)
            self.assertNotIn("alt=media", url)
        saved = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("synthetic@example.invalid", saved)
        self.assertNotIn("functionName", saved)

    def test_projects_reconcile_parent_and_execution_status(self):
        result = inventory.collect_inventory(
            FakeTransport(), ["script-bound", "script-standalone", "script-missing"], now=NOW
        )
        bound, standalone, missing = result["scriptProjects"]
        self.assertEqual(bound["parentKind"], "bound")
        self.assertEqual(bound["parentSpreadsheet"]["id"], "sheet-a")
        self.assertIsNone(bound["driveFile"])
        self.assertEqual(
            bound["executions"]["metrics"],
            {
                "granularity": "DAILY",
                "totalExecutions": 5,
                "failedExecutions": 1,
                "activeUserDays": 3,
                "latestEndTime": "2026-12-19T00:00:00Z",
            },
        )
        self.assertEqual(bound["executions"]["processes"]["statuses"], {"COMPLETED": 1, "FAILED": 1})
        self.assertTrue(bound["executions"]["processes"]["hasNextPage"])
        self.assertEqual(bound["executions"]["processes"]["latestStartTime"], "2026-12-19T00:00:00Z")
        self.assertEqual(standalone["parentKind"], "standalone")
        self.assertEqual(standalone["driveFile"]["id"], "script-standalone")
        self.assertEqual(
            standalone["executions"]["metrics"], {"error": {"endpoint": "projects.getMetrics", "httpStatus": 403}}
        )
        self.assertEqual(standalone["executions"]["processes"]["sampled"], 0)
        self.assertEqual(missing["status"], "failed")
        self.assertEqual(missing["parentKind"], "unknown")
        self.assertEqual(missing["error"]["httpStatus"], 404)
        self.assertEqual(result["summary"]["script_projects_fetched"], 2)
        self.assertEqual(result["summary"]["script_projects_failed"], 1)
        self.assertEqual(result["summary"]["execution_metric_failures"], 1)
        self.assertEqual(result["summary"]["execution_process_failures"], 0)
        self.assertEqual(result["summary"]["bound_to_enumerated_spreadsheet"], 1)
        self.assertEqual(result["summary"]["script_files_without_project"], 1)
        self.assertEqual(result["generated_at"], "2026-12-19T01:02:03Z")

    def test_executions_can_be_skipped(self):
        transport = FakeTransport()
        result = inventory.collect_inventory(transport, ["script-bound"], executions=False, now=NOW)
        self.assertEqual(result["scriptProjects"][0]["executions"], {"metrics": None, "processes": None})
        self.assertEqual(result["summary"]["execution_metric_failures"], 0)
        self.assertEqual(result["summary"]["execution_process_failures"], 0)
        self.assertFalse(any("metrics" in url or "processes" in url for url, _ in transport.calls))

    def test_script_id_parsing_deduplicates_and_rejects_bad_values(self):
        with tempfile.TemporaryDirectory() as folder:
            listing = Path(folder) / "ids.txt"
            listing.write_text("# comment\nscript-b\n\nscript-a\nscript-b\n", encoding="utf-8")
            self.assertEqual(inventory.parse_script_ids(["script-a"], [listing]), ["script-a", "script-b"])
            with self.assertRaises(ValueError):
                inventory.parse_script_ids(["bad id"])

    def test_write_inventory_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            inventory.write_inventory({"format_version": 1}, output)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), {"format_version": 1})
            with self.assertRaises(FileExistsError):
                inventory.write_inventory({"format_version": 1}, output)

    def test_main_with_mocks_prints_only_counts(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--script-id", "script-bound", "--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: FakeTransport(),
                    now=NOW,
                )
            self.assertEqual(code, 0)
            shown = stdout.getvalue()
            self.assertIn("2件", shown)
            self.assertNotIn("Alpha sheet", shown)
            self.assertNotIn("sheet-a", shown)
            self.assertNotIn("script-bound", shown)
            self.assertTrue(output.is_file())

    def test_main_drive_failure_writes_nothing(self):
        class BrokenTransport:
            def get_json(self, url, params):
                raise inventory.InventoryError("synthetic", 503)

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: BrokenTransport(),
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())

    def test_default_output_is_in_private_inventory_folder(self):
        output = inventory.default_output_path(NOW)
        self.assertEqual(output.parent.name, "inventory")
        self.assertEqual(output.parent.parent.name, ".spsheet-auto")
        self.assertTrue(output.name.startswith("inventory-"))
        self.assertTrue(output.name.endswith(".json"))


def _edge(from_kind, from_id, relation, to_kind, to_id, resolved=True, **extra):
    edge = {
        "fromKind": from_kind,
        "fromId": from_id,
        "relation": relation,
        "toKind": to_kind,
        "toId": to_id,
        "resolved": resolved,
    }
    edge.update(extra)
    return edge


class RelationsTest(unittest.TestCase):
    def test_default_unchanged_without_relation_options(self):
        transport = FakeTransport()
        result = inventory.collect_inventory(transport, ["script-bound"], now=NOW)
        self.assertNotIn("forms", result)
        self.assertNotIn("relations", result)
        self.assertNotIn("relationChecks", result)
        self.assertNotIn("forms", result["summary"])
        for _url, params in transport.calls:
            self.assertNotIn(inventory.FORM_MIME, params.get("q", ""))
        self.assertNotIn(inventory.FORM_READONLY_SCOPE, inventory.SCOPES)
        self.assertNotIn(inventory.SPREADSHEET_READONLY_SCOPE, inventory.SCOPES)
        args = inventory.build_parser().parse_args([])
        self.assertFalse(args.relations)
        self.assertIsNone(args.max_targets)
        self.assertEqual(args.form_id, [])

    def test_relations_enumerates_forms_reconciles_parents_and_candidates(self):
        calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            calls.append((kind, ident, parent_id, parent_kind))
            if ident == "script-bound":
                # 検出先（script-orphan）を再帰取得してはいけない．
                return [_edge("script", ident, "linkedScript", "script", "script-orphan")]
            return []

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(),
                ["script-bound", "script-form-bound", "script-bound-outside", "script-standalone"],
                executions=False,
                now=NOW,
                relations=True,
            )
        self.assertEqual([entry["id"] for entry in result["forms"]], ["form-a", "form-b"])
        self.assertEqual(result["summary"]["forms"], 2)
        bound_to = [edge for edge in result["relations"] if edge["relation"] == "boundTo"]
        self.assertEqual(
            bound_to,
            [
                _edge("script", "script-bound", "boundTo", "spreadsheet", "sheet-a"),
                _edge("script", "script-bound-outside", "boundTo", "unknown", "outside-1", False),
                _edge("script", "script-form-bound", "boundTo", "form", "form-a"),
            ],
        )
        projects = {p["scriptId"]: p for p in result["scriptProjects"]}
        self.assertEqual(projects["script-form-bound"]["parentForm"]["id"], "form-a")
        self.assertIsNone(projects["script-bound"]["parentForm"])
        self.assertEqual(result["summary"]["bound_to_enumerated_form"], 1)
        self.assertEqual(result["summary"]["bound_to_enumerated_parent"], 2)
        # --relationsと--script-idだけではGASソースを取得しない．親の照合だけを行う．
        # script-orphanは候補止まり．
        self.assertEqual(calls, [])
        self.assertNotIn("linkedScript", [edge["relation"] for edge in result["relations"]])
        checks = {(c["kind"], c["id"]): c["status"] for c in result["relationChecks"]}
        self.assertEqual(checks[("script", "script-orphan")], "candidate")
        self.assertEqual(result["summary"]["relation_candidates"], 1)
        self.assertEqual(result["summary"]["relation_targets"], 0)
        self.assertEqual(result["summary"]["relation_fetched"], 0)
        self.assertTrue(result["source"]["relationsEnabled"])
        self.assertFalse(result["source"]["contentFetched"])
        self.assertIn("セル値とソースは取得しません", result["source"]["note"])

    def test_explicit_targets_only_and_gas_id_joins_script_ids(self):
        calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            calls.append((kind, ident, parent_id, parent_kind))
            return [
                _edge(
                    kind, ident, "linkedScript", "script", "script-bound", body="synthetic-body", formula="=SYNTHETIC()"
                ),
                _edge(kind, ident, "mentions", "spreadsheet", "sheet-a", resolved="yes"),
                _edge(kind, None, "unresolvedFrom", "spreadsheet", None, False),
                _edge(
                    kind,
                    ident,
                    "openById",
                    "spreadsheet",
                    None,
                    True,
                    line=4,
                    dynamic=True,
                    location={"sheetId": 7, "cell": "B2", "targetSheetId": 9, "formula": "=SYNTHETIC()"},
                ),
                {"fromKind": kind, "relation": "broken"},
            ]

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(),
                [],
                executions=False,
                now=NOW,
                form_ids=["form-b"],
                sheet_ids=["sheet-b"],
                gas_ids=["script-standalone"],
            )
        self.assertEqual([p["scriptId"] for p in result["scriptProjects"]], ["script-standalone"])
        self.assertEqual(result["summary"]["script_ids_requested"], 1)
        self.assertEqual(
            calls,
            [
                ("form", "form-b", None, None),
                ("spreadsheet", "sheet-b", None, None),
                ("script", "script-standalone", None, None),
            ],
        )
        for edge in result["relations"]:
            self.assertLessEqual(
                set(edge),
                {"fromKind", "fromId", "relation", "toKind", "toId", "resolved", "line", "dynamic", "location"},
            )
            if "location" in edge:
                self.assertLessEqual(
                    set(edge["location"]), {"sheetId", "cell", "setting", "settingIndex", "targetSheetId"}
                )
        mentions = [e for e in result["relations"] if e["relation"] == "mentions"]
        self.assertTrue(all(e["resolved"] for e in mentions))
        # fromId／toIdがNoneの未解決辺も保持し，未解決側はresolved=Falseへそろえる．
        unresolved = [e for e in result["relations"] if e["relation"] == "unresolvedFrom"]
        self.assertEqual(len(unresolved), 3)
        for edge in unresolved:
            self.assertIsNone(edge["fromId"])
            self.assertIsNone(edge["toId"])
            self.assertFalse(edge["resolved"])
        positioned = [e for e in result["relations"] if e["relation"] == "openById"]
        self.assertEqual(len(positioned), 3)
        for edge in positioned:
            self.assertIsNone(edge["toId"])
            self.assertFalse(edge["resolved"])
            self.assertEqual(edge["line"], 4)
            self.assertTrue(edge["dynamic"])
            self.assertEqual(edge["location"], {"sheetId": 7, "cell": "B2", "targetSheetId": 9})
        self.assertTrue(result["source"]["contentFetched"])
        self.assertNotIn("セル値とソースは取得しません", result["source"]["note"])
        self.assertIn("保存しません", result["source"]["note"])
        saved = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("synthetic-body", saved)
        self.assertNotIn("SYNTHETIC()", saved)

    def test_all_flags_select_all_of_each_kind(self):
        calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            calls.append((kind, ident))
            return []

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(),
                ["script-bound"],
                executions=False,
                now=NOW,
                all_forms=True,
                all_sheets=True,
                all_gas=True,
            )
        self.assertEqual({kind for kind, _ in calls}, {"form", "spreadsheet", "script"})
        self.assertEqual({ident for kind, ident in calls if kind == "form"}, {"form-a", "form-b"})
        self.assertEqual({ident for kind, ident in calls if kind == "spreadsheet"}, {"sheet-a", "sheet-b"})
        self.assertEqual(
            {ident for kind, ident in calls if kind == "script"}, {"script-bound", "script-standalone", "script-orphan"}
        )
        self.assertEqual(result["summary"]["relation_targets"], 7)
        self.assertEqual(result["summary"]["relation_candidates"], 0)
        self.assertTrue(result["source"]["contentFetched"])

    def test_max_targets_marks_unprocessed(self):
        calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            calls.append(ident)
            return []

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(),
                [],
                executions=False,
                now=NOW,
                max_targets=1,
                gas_ids=["script-bound", "script-standalone", "script-form-bound"],
            )
        self.assertEqual(calls, ["script-bound"])
        checks = result["relationChecks"][:3]
        self.assertEqual([c["status"] for c in checks], ["ok", "not_processed", "not_processed"])
        self.assertEqual(checks[1]["reason"], "max_targets")
        self.assertEqual(result["summary"]["relation_not_processed"], 2)

    def test_parallel_result_matches_serial_result(self):
        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            # 先に始めた対象ほど遅く終わらせる．
            time.sleep({"form-a": 0.05, "form-b": 0.03}.get(ident, 0))
            if ident == "sheet-b":
                raise inventory.InventoryError("synthetic", 503)
            return [_edge(kind, ident, "IMPORTRANGE", "spreadsheet", "sheet-a")]

        def collect(workers):
            return inventory.collect_inventory(
                FakeTransport(),
                ["script-bound", "script-form-bound", "script-standalone"],
                now=NOW,
                all_forms=True,
                all_sheets=True,
                all_gas=True,
                workers=workers,
            )

        with patch.object(inventory, "_fetch_links", fake_fetch):
            self.assertEqual(collect(4), collect(1))

    def test_reuse_refetches_only_changed_targets(self):
        calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            calls.append(ident)
            return [_edge(kind, ident, "IMPORTRANGE", "spreadsheet", "sheet-a")]

        def collect(previous=None):
            calls.clear()
            return inventory.collect_inventory(
                FakeTransport(),
                ["script-bound"],
                executions=False,
                now=NOW,
                all_forms=True,
                all_sheets=True,
                gas_ids=["script-bound"],
                previous=previous,
            )

        with patch.object(inventory, "_fetch_links", fake_fetch):
            first = json.loads(json.dumps(collect()))
            second = collect(first)
            # フォームは，回答先の変更が更新時刻に表れる保証がない．
            self.assertEqual(calls, ["form-a", "form-b"])
            self.assertEqual(second["relations"], first["relations"])
            self.assertEqual(second["summary"]["relation_reused"], 3)

            changed = json.loads(json.dumps(second))
            next(entry for entry in changed["spreadsheets"] if entry["id"] == "sheet-b")["modifiedTime"] = "older"
            next(entry for entry in changed["scriptProjects"])["parentId"] = "moved"
            self.assertEqual(collect(changed)["relations"], first["relations"])
            self.assertEqual(calls, ["script-bound", "form-a", "form-b", "sheet-b"])

            for key, value in (("relationVersion", 0), ("relationVersion", None)):
                other = json.loads(json.dumps(first))
                other["source"][key] = value
                collect(other)
                self.assertEqual(len(calls), 5)
            mixed = json.loads(json.dumps(first))
            mixed["summary"]["structure_files"] = 1
            collect(mixed)
            self.assertEqual(len(calls), 5)

    def test_interrupt_keeps_results_that_finished_out_of_order(self):
        third_started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def fetch(_transport, kind, ident, **options):
            if ident == "sheet-a":
                # With two workers, C cannot start until B has finished.
                self.assertTrue(third_started.wait(10))
                raise KeyboardInterrupt
            if ident == "sheet-c":
                third_started.set()
                release.wait(10)
            return [_edge(kind, ident, "IMPORTRANGE", "spreadsheet", "sheet-a")]

        with patch.object(inventory, "_fetch_links", fetch):
            result = inventory.collect_inventory(
                FakeTransport(), [], executions=False, now=NOW, sheet_ids=["sheet-a", "sheet-b", "sheet-c"], workers=2
            )
        checks = {check["id"]: check for check in result["relationChecks"] if check["kind"] == "spreadsheet"}
        self.assertEqual(checks["sheet-a"]["reason"], "interrupted_in_flight")
        self.assertEqual((checks["sheet-b"]["status"], checks["sheet-b"]["received"]), ("ok", True))
        self.assertTrue(result["source"]["contentFetched"])
        self.assertEqual(checks["sheet-c"]["reason"], "interrupted_in_flight")
        self.assertEqual(result["summary"]["relation_not_processed"], 2)

    def test_interrupted_details_are_saved_and_resumed(self):
        calls = []
        stop_at = ["sheet-b"]

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            if ident in stop_at:
                raise KeyboardInterrupt
            calls.append(ident)
            return [_edge(kind, ident, "IMPORTRANGE", "spreadsheet", "sheet-a")]

        def main(output, *options):
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--all-sheets", "--without-executions", "--output", str(output), *options],
                    credentials_loader=lambda *_a, **_k: object(),
                    transport_factory=lambda _c: FakeTransport(),
                    now=NOW,
                )
            return code, json.loads(output.read_text(encoding="utf-8"))

        with (
            tempfile.TemporaryDirectory() as folder,
            private_dir(folder),
            patch.object(inventory, "_fetch_links", fake_fetch),
        ):
            code, saved = main(Path(folder) / "inventory-1.json")
            self.assertEqual(code, 130)
            checks = {check["id"]: check for check in saved["relationChecks"] if check["kind"] == "spreadsheet"}
            self.assertEqual(checks["sheet-a"]["status"], "ok")
            self.assertEqual(
                (checks["sheet-b"]["status"], checks["sheet-b"]["reason"]), ("not_processed", "interrupted_in_flight")
            )
            self.assertEqual(saved["summary"]["relation_not_processed"], 1)

            stop_at.clear()
            code, saved = main(Path(folder) / "inventory-2.json", "--reuse")
            self.assertEqual(code, 0)
            self.assertEqual(calls, ["sheet-a", "sheet-b"])
            self.assertEqual({edge["fromId"] for edge in saved["relations"]}, {"sheet-a", "sheet-b"})

    def test_relation_failures_recorded_without_raw_error(self):
        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            if ident == "script-bound":
                raise inventory.InventoryError("synthetic-secret-body", 403)
            if ident == "script-standalone":
                raise ValueError("synthetic-secret-value")
            return []

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(),
                [],
                executions=False,
                now=NOW,
                gas_ids=["script-bound", "script-standalone", "script-form-bound"],
            )
        failed = {c["id"]: c for c in result["relationChecks"] if c["status"] == "failed"}
        self.assertEqual(failed["script-bound"]["error"], {"httpStatus": 403})
        self.assertEqual(failed["script-standalone"]["error"], {"httpStatus": None})
        self.assertEqual(result["summary"]["relation_failed"], 2)
        self.assertEqual(result["summary"]["relation_fetched"], 1)
        # モックがtransportを呼ばずに失敗した場合は未受信，成功した場合は受信・解析成功として区別する．
        by_id = {c["id"]: c for c in result["relationChecks"] if c["kind"] == "script"}
        self.assertEqual((by_id["script-bound"]["received"], by_id["script-bound"]["parsed"]), (False, False))
        self.assertEqual((by_id["script-standalone"]["received"], by_id["script-standalone"]["parsed"]), (False, False))
        self.assertEqual((by_id["script-form-bound"]["received"], by_id["script-form-bound"]["parsed"]), (True, True))
        self.assertEqual(result["summary"]["relation_received"], 1)
        self.assertEqual(result["summary"]["relation_parse_failed"], 0)
        self.assertTrue(result["source"]["contentFetched"])
        self.assertTrue(result["source"]["contentParsed"])
        self.assertNotIn("synthetic-secret", json.dumps(result, ensure_ascii=False))

    def test_received_but_parse_failed_is_not_recorded_as_unfetched(self):
        # GASの詳細応答を受信した後に本文の形が違う場合，取得済みだが解析失敗として残す．
        class ParseFailTransport(FakeTransport):
            def get_json(self, url, params):
                if url.endswith("/projects/script-bound/content"):
                    self.calls.append((url, dict(params)))
                    return {
                        "scriptId": "script-bound",
                        "files": [{"source": "synthetic-secret-canary"}, {"name": "no-source"}],
                    }
                return super().get_json(url, params)

        result = inventory.collect_inventory(
            ParseFailTransport(), [], executions=False, now=NOW, gas_ids=["script-bound"]
        )
        self.assertTrue(result["source"]["contentFetched"])
        self.assertFalse(result["source"]["contentParsed"])
        self.assertNotIn("セル値とソースは取得しません", result["source"]["note"])
        self.assertIn("保存しません", result["source"]["note"])
        checks = {c["id"]: c for c in result["relationChecks"] if c["kind"] == "script"}
        self.assertEqual(checks["script-bound"]["status"], "failed")
        self.assertEqual((checks["script-bound"]["received"], checks["script-bound"]["parsed"]), (True, False))
        self.assertEqual(result["summary"]["relation_received"], 1)
        self.assertEqual(result["summary"]["relation_parse_failed"], 1)
        self.assertEqual(result["summary"]["relation_fetched"], 0)
        self.assertEqual(result["summary"]["relation_failed"], 1)
        self.assertNotIn("synthetic-secret-canary", json.dumps(result, ensure_ascii=False))

    def test_communication_failure_is_not_recorded_as_received(self):
        class CommFailTransport(FakeTransport):
            def get_json(self, url, params):
                if url.endswith("/projects/script-bound/content"):
                    self.calls.append((url, dict(params)))
                    raise inventory.InventoryError("synthetic-secret-comm", 503)
                return super().get_json(url, params)

        result = inventory.collect_inventory(
            CommFailTransport(), [], executions=False, now=NOW, gas_ids=["script-bound"]
        )
        self.assertFalse(result["source"]["contentFetched"])
        self.assertFalse(result["source"]["contentParsed"])
        self.assertIn("セル値とソースは取得しません", result["source"]["note"])
        checks = {c["id"]: c for c in result["relationChecks"] if c["kind"] == "script"}
        self.assertEqual(checks["script-bound"]["status"], "failed")
        self.assertEqual(checks["script-bound"]["error"], {"httpStatus": 503})
        self.assertEqual((checks["script-bound"]["received"], checks["script-bound"]["parsed"]), (False, False))
        self.assertEqual(result["summary"]["relation_received"], 0)
        self.assertEqual(result["summary"]["relation_parse_failed"], 0)
        self.assertNotIn("synthetic-secret-comm", json.dumps(result, ensure_ascii=False))

    def test_seam_failure_after_receipt_is_recorded_as_received(self):
        # _fetch_links側の実装が受信後に例外を出したときも，受信済みとして残す．
        def fake_fetch(transport, _kind, _ident, *, parent_id=None, parent_kind=None):
            transport.get_json("https://script.googleapis.com/v1/projects/script-bound", {})
            raise ValueError("synthetic-secret-after-receive")

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(), [], executions=False, now=NOW, gas_ids=["script-bound"]
            )
        self.assertTrue(result["source"]["contentFetched"])
        self.assertFalse(result["source"]["contentParsed"])
        checks = {c["id"]: c for c in result["relationChecks"] if c["kind"] == "script"}
        self.assertEqual(checks["script-bound"]["status"], "failed")
        self.assertEqual((checks["script-bound"]["received"], checks["script-bound"]["parsed"]), (True, False))
        self.assertEqual(result["summary"]["relation_received"], 1)
        self.assertEqual(result["summary"]["relation_parse_failed"], 1)
        self.assertNotIn("synthetic-secret-after-receive", json.dumps(result, ensure_ascii=False))

    def test_not_executed_target_is_not_recorded_as_received(self):
        def no_fetch(*_a, **_k):
            raise AssertionError("must not fetch with --max-targets 0")

        with patch.object(inventory, "_fetch_links", no_fetch):
            result = inventory.collect_inventory(
                FakeTransport(), [], executions=False, now=NOW, max_targets=0, gas_ids=["script-bound"]
            )
        self.assertFalse(result["source"]["contentFetched"])
        self.assertFalse(result["source"]["contentParsed"])
        self.assertIn("セル値とソースは取得しません", result["source"]["note"])
        checks = {c["id"]: c for c in result["relationChecks"] if c["kind"] == "script"}
        self.assertEqual(checks["script-bound"]["status"], "not_processed")
        self.assertEqual((checks["script-bound"]["received"], checks["script-bound"]["parsed"]), (False, False))
        self.assertEqual(result["summary"]["relation_received"], 0)
        self.assertEqual(result["summary"]["relation_parse_failed"], 0)

    def test_partial_success_separates_received_parsed_and_failed(self):
        class MixedTransport(FakeTransport):
            def get_json(self, url, params):
                if url.endswith("/projects/script-bound/content"):
                    self.calls.append((url, dict(params)))
                    return {"scriptId": "script-bound", "files": [{"name": "no-source"}]}
                if "/forms/form-b" in url:
                    self.calls.append((url, dict(params)))
                    return {"formId": "synthetic-secret-canary"}
                if url.endswith("/spreadsheets/sheet-b"):
                    self.calls.append((url, dict(params)))
                    raise inventory.InventoryError("synthetic", 503)
                if "/forms/form-a" in url:
                    self.calls.append((url, dict(params)))
                    return {"formId": "form-a", "linkedSheetId": "sheet-a"}
                return super().get_json(url, params)

        result = inventory.collect_inventory(
            MixedTransport(),
            [],
            executions=False,
            now=NOW,
            form_ids=["form-a", "form-b"],
            sheet_ids=["sheet-b"],
            gas_ids=["script-bound"],
        )
        self.assertTrue(result["source"]["contentFetched"])
        self.assertTrue(result["source"]["contentParsed"])
        self.assertNotIn("セル値とソースは取得しません", result["source"]["note"])
        self.assertIn("保存しません", result["source"]["note"])
        by_key = {
            (c["kind"], c["id"]): c for c in result["relationChecks"] if c["kind"] in ("form", "spreadsheet", "script")
        }
        self.assertEqual((by_key[("form", "form-a")]["received"], by_key[("form", "form-a")]["parsed"]), (True, True))
        self.assertEqual((by_key[("form", "form-b")]["received"], by_key[("form", "form-b")]["parsed"]), (True, False))
        self.assertEqual(
            (by_key[("spreadsheet", "sheet-b")]["received"], by_key[("spreadsheet", "sheet-b")]["parsed"]),
            (False, False),
        )
        self.assertEqual(
            (by_key[("script", "script-bound")]["received"], by_key[("script", "script-bound")]["parsed"]),
            (True, False),
        )
        self.assertEqual(result["summary"]["relation_received"], 3)
        self.assertEqual(result["summary"]["relation_parse_failed"], 2)
        self.assertEqual(result["summary"]["relation_fetched"], 1)
        self.assertEqual(result["summary"]["relation_failed"], 3)
        self.assertNotIn("synthetic-secret-canary", json.dumps(result, ensure_ascii=False))

    def test_drive_listing_repeated_page_token_fails_without_rerequest(self):
        class RepeatTransport:
            def __init__(self):
                self.calls = 0

            def get_json(self, _url, _params):
                self.calls += 1
                return {"files": [], "nextPageToken": "tok-1"}

        transport = RepeatTransport()
        with self.assertRaises(inventory.InventoryError):
            inventory.enumerate_drive_files(transport, inventory.SPREADSHEET_MIME)
        # 初回と，tok-1で要求した2回目まで．再登場したトークンは再要求しない．
        self.assertEqual(transport.calls, 2)

    def test_drive_listing_with_a_malformed_page_token_is_not_complete(self):
        for bad in (123, True, ["tok"]):
            for pages in ([bad], ["tok-1", bad]):
                with self.subTest(pages=pages), self.assertRaises(inventory.InventoryError):
                    replies = iter(pages)
                    transport = SimpleNamespace(
                        get_json=lambda _url, _params, replies=replies: {"files": [], "nextPageToken": next(replies)}
                    )
                    inventory.enumerate_drive_files(transport, inventory.SPREADSHEET_MIME)
        for last in ({}, {"nextPageToken": ""}, {"nextPageToken": None}):
            transport = SimpleNamespace(get_json=lambda _url, _params, last=last: {"files": [], **last})
            self.assertEqual(inventory.enumerate_drive_files(transport, inventory.SPREADSHEET_MIME)[0], [])

    def test_unknown_parent_kind_is_passed_to_fetch(self):
        calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            calls.append((kind, ident, parent_id, parent_kind))
            return []

        with patch.object(inventory, "_fetch_links", fake_fetch):
            result = inventory.collect_inventory(
                FakeTransport(),
                [],
                executions=False,
                now=NOW,
                gas_ids=["script-bound", "script-form-bound", "script-bound-outside"],
            )
        self.assertEqual(
            calls,
            [
                ("script", "script-bound", "sheet-a", "spreadsheet"),
                ("script", "script-form-bound", "form-a", "form"),
                ("script", "script-bound-outside", "outside-1", "unknown"),
            ],
        )
        bound_to = [e for e in result["relations"] if e["relation"] == "boundTo"]
        self.assertIn(_edge("script", "script-bound-outside", "boundTo", "unknown", "outside-1", False), bound_to)

    def test_structure_recursion_error_is_per_file_failure(self):
        def fake_structure(path):
            if Path(path).name == "deep.json":
                raise RecursionError("synthetic-deep-structure")
            return [_edge("spreadsheet", "sheet-a", "IMPORTRANGE", "spreadsheet", "sheet-b")]

        with (
            patch.object(inventory, "_structure_links", fake_structure),
            patch.object(inventory, "_fetch_links", lambda *a, **k: []),
        ):
            with tempfile.TemporaryDirectory() as folder:
                deep = Path(folder) / "deep.json"
                good = Path(folder) / "good.json"
                deep.write_text("{}", encoding="utf-8")
                good.write_text("{}", encoding="utf-8")
                result = inventory.collect_inventory(
                    FakeTransport(), [], executions=False, now=NOW, structure_jsons=[deep, good]
                )
        checks = [c for c in result["relationChecks"] if c["kind"] == "structure"]
        self.assertEqual([(c["id"], c["status"]) for c in checks], [(str(deep), "failed"), (str(good), "ok")])
        self.assertEqual(result["summary"]["structure_failed"], 1)
        self.assertEqual(result["summary"]["structure_files"], 2)
        self.assertEqual(
            result["relations"], [_edge("spreadsheet", "sheet-a", "IMPORTRANGE", "spreadsheet", "sheet-b")]
        )
        self.assertNotIn("synthetic-deep-structure", json.dumps(result, ensure_ascii=False))

    def test_structure_json_edges_and_failure(self):
        def fake_structure(path):
            if Path(path).name == "broken.json":
                raise ValueError("synthetic-secret-structure")
            return [
                _edge("spreadsheet", "sheet-a", "importsScript", "script", "script-bound"),
                _edge("spreadsheet", "sheet-a", "importsScript", "script", "script-bound"),
                _edge("spreadsheet", None, "IMPORTRANGE", "spreadsheet", "sheet-a"),
            ]

        fetch_calls = []
        with (
            patch.object(inventory, "_structure_links", fake_structure),
            patch.object(inventory, "_fetch_links", lambda *a, **k: fetch_calls.append(a) or []),
        ):
            with tempfile.TemporaryDirectory() as folder:
                good = Path(folder) / "good.json"
                good.write_text("{}", encoding="utf-8")
                result = inventory.collect_inventory(
                    FakeTransport(), [], executions=False, now=NOW, structure_jsons=[good, Path(folder) / "broken.json"]
                )
        self.assertEqual(fetch_calls, [])
        # 重複辺は1件にまとめる．fromIdがNoneの辺も保持する（Noneが先に並ぶ）．
        self.assertEqual(
            result["relations"],
            [
                _edge("spreadsheet", None, "IMPORTRANGE", "spreadsheet", "sheet-a"),
                _edge("spreadsheet", "sheet-a", "importsScript", "script", "script-bound"),
            ],
        )
        checks = {c["id"]: c for c in result["relationChecks"] if c["kind"] == "structure"}
        self.assertEqual(checks[str(good)]["status"], "ok")
        self.assertEqual(checks[str(good)]["relationCount"], 2)
        self.assertEqual(result["summary"]["structure_failed"], 1)
        # 構造JSONはオフライン解析なので，未受信だが解析成否は区別する．
        self.assertEqual((checks[str(good)]["received"], checks[str(good)]["parsed"]), (False, True))
        self.assertFalse(result["source"]["contentFetched"])
        self.assertFalse(result["source"]["contentParsed"])
        self.assertIn("構造JSONから参照を抽出しました", result["source"]["note"])
        self.assertIn("セル値とソースは取得しません", result["source"]["note"])
        self.assertNotIn("synthetic-secret-structure", json.dumps(result, ensure_ascii=False))

    def test_main_relations_scopes_only_when_needed(self):
        seen = {}

        def loader(_credentials, _token, *, scopes):
            seen["scopes"] = scopes
            return object()

        fetch_calls = []

        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            fetch_calls.append((kind, ident))
            return []

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "relations.json"
            with patch.object(inventory, "_fetch_links", fake_fetch):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        ["--relations", "--script-id", "script-bound", "--without-executions", "--output", str(output)],
                        credentials_loader=loader,
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 0)
            self.assertEqual(seen["scopes"], inventory.BASE_SCOPES)
            # --relationsと--script-idだけでは詳細取得（ソース取得を含む）をしない．
            self.assertEqual(fetch_calls, [])
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertIn("forms", saved)
            self.assertIn("relations", saved)
            self.assertIn("relationChecks", saved)
            self.assertFalse(saved["source"]["contentFetched"])
            self.assertIn("セル値とソースは取得しません", saved["source"]["note"])

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "targets.json"
            with patch.object(inventory, "_fetch_links", fake_fetch):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        [
                            "--form-id",
                            "form-a",
                            "--sheet-id",
                            "sheet-a",
                            "--without-executions",
                            "--output",
                            str(output),
                        ],
                        credentials_loader=loader,
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 0)
            self.assertIn(inventory.FORM_READONLY_SCOPE, seen["scopes"])
            self.assertIn(inventory.SPREADSHEET_READONLY_SCOPE, seen["scopes"])
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertTrue(saved["source"]["contentFetched"])
            self.assertNotIn("セル値とソースは取得しません", saved["source"]["note"])

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "offline.json"
            structure = Path(folder) / "structure.json"
            structure.write_text("{}", encoding="utf-8")
            with patch.object(inventory, "_structure_links", lambda _p: []):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        ["--structure-json", str(structure), "--without-executions", "--output", str(output)],
                        credentials_loader=loader,
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 0)
            self.assertEqual(seen["scopes"], inventory.BASE_SCOPES)

    def test_main_zero_max_targets_excludes_form_and_sheet_read_scopes_only(self):
        seen = {}

        def loader(_credentials, _token, *, scopes):
            seen["scopes"] = scopes
            return object()

        def no_fetch(*_a, **_k):
            raise AssertionError("must not fetch with --max-targets 0")

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "zero.json"
            with patch.object(inventory, "_fetch_links", no_fetch):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        [
                            "--form-id",
                            "form-a",
                            "--sheet-id",
                            "sheet-a",
                            "--gas-id",
                            "script-bound",
                            "--max-targets",
                            "0",
                            "--without-executions",
                            "--output",
                            str(output),
                        ],
                        credentials_loader=loader,
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 1)  # 未処理として部分失敗になる
            # 詳細取得は行われないためフォーム・シートの読み取り権限は不要だが，
            # scriptId照合に使うGASの基本権限は残す．
            self.assertEqual(seen["scopes"], inventory.BASE_SCOPES)
            self.assertNotIn(inventory.FORM_READONLY_SCOPE, seen["scopes"])
            self.assertNotIn(inventory.SPREADSHEET_READONLY_SCOPE, seen["scopes"])
            self.assertIn("https://www.googleapis.com/auth/script.projects.readonly", seen["scopes"])

        # 上限が0でない場合は従来どおり両方を求める．
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "one.json"
            with patch.object(inventory, "_fetch_links", lambda *a, **k: []):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        [
                            "--form-id",
                            "form-a",
                            "--sheet-id",
                            "sheet-a",
                            "--max-targets",
                            "2",
                            "--without-executions",
                            "--output",
                            str(output),
                        ],
                        credentials_loader=loader,
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 0)
            self.assertIn(inventory.FORM_READONLY_SCOPE, seen["scopes"])
            self.assertIn(inventory.SPREADSHEET_READONLY_SCOPE, seen["scopes"])

    def test_main_insufficient_relation_scopes_stops_before_api(self):
        with self.assertRaises(inventory.InventoryError):
            inventory._require_scopes(
                SimpleNamespace(scopes=list(inventory.BASE_SCOPES), granted_scopes=list(inventory.BASE_SCOPES)),
                inventory.required_scopes(False, relation_scopes=(inventory.FORM_READONLY_SCOPE,)),
            )

        def loader(_credentials, _token, *, scopes):
            raise inventory.InventoryError("トークンの権限が不足しています．")

        def no_transport(_credentials):
            raise AssertionError("must not enumerate after scope failure")

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--form-id", "form-a", "--without-executions", "--output", str(output)],
                    credentials_loader=loader,
                    transport_factory=no_transport,
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())

    def test_main_invalid_target_id_stops_before_login(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--form-id", "bad id", "--output", str(output)],
                    credentials_loader=lambda *_a, **_k: self.fail("must not log in"),
                    transport_factory=lambda _c: self.fail("must not enumerate"),
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())

    def test_main_relation_failure_saves_partially_and_exits_1(self):
        def fake_fetch(_transport, kind, ident, *, parent_id=None, parent_kind=None):
            raise inventory.InventoryError("synthetic", 503)

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with patch.object(inventory, "_fetch_links", fake_fetch):
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    # 詳細取得の失敗は，明示した--gas-idで試みた場合の契約として確かめる．
                    code = inventory.main(
                        ["--gas-id", "script-bound", "--without-executions", "--output", str(output)],
                        credentials_loader=lambda *_a, **_k: object(),
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 1)
            self.assertIn("一部の対象で関係を調べられませんでした", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["relation_failed"], 1)

    def test_main_zero_max_targets_is_explicit_partial(self):
        def no_fetch(*_a, **_k):
            raise AssertionError("must not fetch with --max-targets 0")

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stderr = StringIO()
            with patch.object(inventory, "_fetch_links", no_fetch):
                with redirect_stdout(StringIO()), redirect_stderr(stderr):
                    code = inventory.main(
                        [
                            "--gas-id",
                            "script-bound",
                            "--max-targets",
                            "0",
                            "--without-executions",
                            "--output",
                            str(output),
                        ],
                        credentials_loader=lambda *_a, **_k: object(),
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 1)
            self.assertIn("一部の対象で関係を調べられませんでした", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["relationChecks"][0]["status"], "not_processed")
            self.assertEqual(saved["summary"]["relation_not_processed"], 1)


class EdgeNormalizationTest(unittest.TestCase):
    def test_none_ids_are_preserved_and_unresolved_when_target_unknown(self):
        known = {"spreadsheet": {"sheet-a"}, "script": set(), "form": set()}
        edge = inventory._normalize_edge(_edge("spreadsheet", None, "IMPORTRANGE", "spreadsheet", None, True), known)
        self.assertIsNone(edge["fromId"])
        self.assertIsNone(edge["toId"])
        self.assertFalse(edge["resolved"])
        # 参照元のNoneは保持し，toId側の解決済み表示はそのまま残す．
        edge = inventory._normalize_edge(
            _edge("spreadsheet", None, "IMPORTRANGE", "spreadsheet", "elsewhere", True), known
        )
        self.assertIsNone(edge["fromId"])
        self.assertEqual(edge["toId"], "elsewhere")
        self.assertTrue(edge["resolved"])
        # resolvedがboolでない場合は，既知IDで判定し直す．
        edge = inventory._normalize_edge(
            _edge("spreadsheet", "sheet-a", "mentions", "spreadsheet", "sheet-a", "yes"), known
        )
        self.assertTrue(edge["resolved"])
        edge = inventory._normalize_edge(
            _edge("spreadsheet", "sheet-a", "mentions", "spreadsheet", "missing", "yes"), known
        )
        self.assertFalse(edge["resolved"])
        # 種別・関係が欠ける，IDの型が違う辺は捨てる．
        self.assertIsNone(inventory._normalize_edge({"fromKind": "spreadsheet", "relation": "broken"}, known))
        self.assertIsNone(
            inventory._normalize_edge(_edge("spreadsheet", 123, "mentions", "spreadsheet", "sheet-a"), known)
        )
        self.assertIsNone(inventory._normalize_edge(["not-a-dict"], known))

    def test_position_allowlist_keeps_only_typed_non_secret_items(self):
        known = {"spreadsheet": set(), "script": set(), "form": set()}
        edge = inventory._normalize_edge(
            _edge(
                "script",
                "script-a",
                "openById",
                "spreadsheet",
                None,
                False,
                line=12,
                dynamic=True,
                location={
                    "sheetId": 7,
                    "cell": "B2",
                    "setting": "dataValidation",
                    "settingIndex": 0,
                    "targetSheetId": 9,
                    "formula": "=SYNTHETIC()",
                    "sheetName": "synthetic-secret",
                },
                source="synthetic-body",
                url="https://synthetic.invalid/secret",
                body="synthetic-body",
            ),
            known,
        )
        self.assertEqual(edge["line"], 12)
        self.assertTrue(edge["dynamic"])
        self.assertEqual(
            edge["location"],
            {"sheetId": 7, "cell": "B2", "setting": "dataValidation", "settingIndex": 0, "targetSheetId": 9},
        )
        self.assertEqual(
            set(edge), {"fromKind", "fromId", "relation", "toKind", "toId", "resolved", "line", "dynamic", "location"}
        )
        # 型や値が許可リスト外の位置情報は，その項目だけ落とす．
        edge = inventory._normalize_edge(
            _edge(
                "spreadsheet",
                "sheet-a",
                "IMPORTRANGE",
                "spreadsheet",
                None,
                False,
                line=True,
                dynamic="yes",
                location={
                    "sheetId": "7",
                    "cell": "=SYNTHETIC()",
                    "setting": "bad setting",
                    "settingIndex": -1,
                    "targetSheetId": "9",
                },
            ),
            known,
        )
        self.assertEqual(set(edge), {"fromKind", "fromId", "relation", "toKind", "toId", "resolved"})
        edge = inventory._normalize_edge(
            _edge(
                "spreadsheet",
                "sheet-a",
                "IMPORTRANGE",
                "spreadsheet",
                None,
                False,
                line=0,
                location={"sheetId": -1, "cell": "A0", "targetSheetId": -2},
            ),
            known,
        )
        self.assertEqual(set(edge), {"fromKind", "fromId", "relation", "toKind", "toId", "resolved"})

    def test_position_differences_are_not_collapsed_and_sort_with_none(self):
        known = {"spreadsheet": set(), "script": set(), "form": set()}
        base = _edge(
            "spreadsheet",
            "sheet-a",
            "IMPORTRANGE",
            "spreadsheet",
            None,
            False,
            dynamic=True,
            location={"sheetId": 7, "cell": "B2"},
        )
        same_core_other_cell = _edge(
            "spreadsheet",
            "sheet-a",
            "IMPORTRANGE",
            "spreadsheet",
            None,
            False,
            dynamic=True,
            location={"sheetId": 7, "cell": "A2", "targetSheetId": 3},
        )
        none_from = _edge("spreadsheet", None, "IMPORTRANGE", "spreadsheet", "sheet-a", True, dynamic=False)
        edges = [inventory._normalize_edge(item, known) for item in (base, same_core_other_cell, none_from, dict(base))]
        keys = [inventory._edge_key(edge) for edge in edges]
        self.assertEqual(keys[0], keys[3])
        self.assertNotEqual(keys[0], keys[1])
        ordered = sorted(edges, key=inventory._edge_key)
        self.assertIsNone(ordered[0]["fromId"])
        self.assertEqual([edge["location"]["cell"] for edge in ordered[1:] if edge["location"]], ["A2", "B2", "B2"])


class DetailedTransport(FakeTransport):
    """Drive／projectはFakeTransportへ委ね，詳細GETだけ実抽出向け応答を返す．"""

    BOOK = "bookAlpha1234567890ABCDE"
    OTHER = "synthetic-other-spreadsheet-123456"
    OTHER2 = "synthetic-second-spreadsheet-12345"
    OTHER3 = "synthetic-third-spreadsheet-123456"
    SECRET = "synthetic-secret-canary"

    def get_json(self, url, params):
        if "/forms/form-a" in url:
            self.calls.append((url, dict(params)))
            return {"formId": "form-a", "linkedSheetId": "sheet-a", "info": {"title": self.SECRET}}
        if "/forms/form-b" in url:
            self.calls.append((url, dict(params)))
            return {"formId": "form-b"}
        if url.endswith("/spreadsheets/sheet-b"):
            self.calls.append((url, dict(params)))
            return {
                "spreadsheetId": "sheet-b",
                "properties": {"locale": "en_US"},
                "sheets": [
                    {
                        "properties": {"sheetId": 7, "title": "Data", "sheetType": "GRID"},
                        "data": [
                            {
                                "startRow": 1,
                                "startColumn": 0,
                                "rowData": [
                                    {
                                        "values": [
                                            {
                                                "userEnteredValue": {
                                                    "formulaValue": f'=IMPORTRANGE("x"&A1,"S!A1")&"{self.SECRET}"'
                                                }
                                            },
                                            {
                                                "userEnteredValue": {
                                                    "formulaValue": f'=IMPORTRANGE("{self.OTHER}","S!A1")',
                                                    "stringValue": self.SECRET,
                                                },
                                                "dataValidation": {
                                                    "condition": {
                                                        "type": "ONE_OF_RANGE",
                                                        "values": [
                                                            {
                                                                "userEnteredValue": f'=IMPORTRANGE("{self.OTHER2}","S!A1")'
                                                            }
                                                        ],
                                                    }
                                                },
                                            },
                                        ]
                                    },
                                    {
                                        "values": [
                                            {"userEnteredValue": {"formulaValue": "=SUM(A1:B1)"}},
                                        ]
                                    },
                                ],
                            }
                        ],
                        "conditionalFormats": [
                            {
                                "booleanRule": {
                                    "condition": {
                                        "type": "CUSTOM_FORMULA",
                                        "values": [{"userEnteredValue": f'=IMPORTRANGE("{self.OTHER3}","S!A1")'}],
                                    }
                                }
                            }
                        ],
                    }
                ],
            }
        if url.endswith("/projects/script-bound/content"):
            self.calls.append((url, dict(params)))
            source = "\n".join(
                [
                    "// synthetic",
                    f"SpreadsheetApp.openById('{self.BOOK}');",
                    f"SpreadsheetApp.openById('{self.BOOK}');",
                    "SpreadsheetApp.openById(dynamicId);",
                    f"const hidden = '{self.SECRET}';",
                ]
            )
            return {"scriptId": "script-bound", "files": [{"name": "Code", "type": "SERVER_JS", "source": source}]}
        if url.endswith("/projects/script-bound-outside/content"):
            self.calls.append((url, dict(params)))
            source = "\n".join(
                [
                    "function onEdit(e) { return e.source; }",
                    f"SpreadsheetApp.openById('{self.BOOK}');",
                    "function onEdit2(event) { event.range.getValues(); }",
                ]
            )
            return {
                "scriptId": "script-bound-outside",
                "files": [{"name": "Code", "type": "SERVER_JS", "source": source}],
            }
        return super().get_json(url, params)


def _structure_document():
    return {
        "format_version": 2,
        "disclosure": "limited",
        "spreadsheets": [
            {
                "spreadsheet_id": DetailedTransport.BOOK,
                "sheets": [
                    {
                        "name": "SheetA",
                        "sheet_id": 0,
                        "dependencies": [
                            {
                                "reference": {"spreadsheet_id": "importedBook1234567890AB", "resolved": True},
                                "ranges": ["A1"],
                            }
                        ],
                    }
                ],
            },
        ],
        "unfollowed_import_ids": ["unfollowedBook1234567890"],
    }


class RealExtractionIntegrationTest(unittest.TestCase):
    """実抽出処理（inventory_fetch／inventory_links）とモックtransportの結合．"""

    def test_explicit_detail_targets_preserve_positions_and_unresolved(self):
        transport = DetailedTransport()
        with tempfile.TemporaryDirectory() as folder:
            structure = Path(folder) / "structure.json"
            structure.write_text(json.dumps(_structure_document()), encoding="utf-8")
            result = inventory.collect_inventory(
                transport,
                [],
                executions=False,
                now=NOW,
                form_ids=["form-a", "form-b"],
                sheet_ids=["sheet-b"],
                gas_ids=["script-bound"],
                structure_jsons=[structure],
            )
        urls = [url for url, _params in transport.calls]
        self.assertEqual(sum(url.endswith("/projects/script-bound/content") for url in urls), 1)
        self.assertTrue(any("/spreadsheets/sheet-b" in url for url in urls))
        self.assertTrue(any("/forms/form-a" in url for url in urls))
        self.assertTrue(result["source"]["contentFetched"])
        self.assertNotIn("セル値とソースは取得しません", result["source"]["note"])
        self.assertIn("保存しません", result["source"]["note"])

        def find(relation, from_id="__any__", to_id="__any__"):
            return [
                edge
                for edge in result["relations"]
                if edge["relation"] == relation
                and (from_id == "__any__" or edge["fromId"] == from_id)
                and (to_id == "__any__" or edge["toId"] == to_id)
            ]

        # GAS：同じ参照先でも行番号が違えば2件残り，未解決はtoId=Noneで残る．
        opened = find("openById", "script-bound", DetailedTransport.BOOK)
        self.assertEqual([edge["line"] for edge in opened], [2, 3])
        self.assertTrue(all(edge["resolved"] for edge in opened))
        unresolved = find("openById", "script-bound", None)
        self.assertEqual([edge["line"] for edge in unresolved], [4])
        self.assertFalse(unresolved[0]["resolved"])
        # シート：セル位置・設定位置の違いを潰さず，動的参照も残す．
        imported = find("IMPORTRANGE", "sheet-b")
        by_target = {edge["toId"]: edge for edge in imported}
        self.assertEqual(by_target[None]["location"], {"sheetId": 7, "cell": "A2"})
        self.assertTrue(by_target[None]["dynamic"])
        self.assertEqual(by_target[DetailedTransport.OTHER]["location"], {"sheetId": 7, "cell": "B2"})
        self.assertEqual(
            by_target[DetailedTransport.OTHER2]["location"], {"sheetId": 7, "cell": "B2", "setting": "dataValidation"}
        )
        self.assertEqual(
            by_target[DetailedTransport.OTHER3]["location"],
            {"sheetId": 7, "setting": "conditionalFormats", "settingIndex": 0},
        )
        # フォーム：回答先がなければ辺は出さないが，取得自体は成功として記録する．
        self.assertEqual(find("responsesTo", "form-b"), [])
        form_checks = {c["id"]: c["status"] for c in result["relationChecks"] if c["kind"] == "form"}
        self.assertEqual(form_checks, {"form-a": "ok", "form-b": "ok"})
        self.assertEqual(len(find("responsesTo", "form-a", "sheet-a")), 1)
        # 構造JSON：参照元が確定しない未追跡importもfromId=Noneで残す．
        structure_edges = find("IMPORTRANGE", None, "unfollowedBook1234567890")
        self.assertEqual(len(structure_edges), 1)
        self.assertTrue(structure_edges[0]["resolved"])
        self.assertEqual(len(find("IMPORTRANGE", DetailedTransport.BOOK, "importedBook1234567890AB")), 1)
        self.assertIn(_edge("script", "script-bound", "boundTo", "spreadsheet", "sheet-a"), result["relations"])
        saved = json.dumps(result, ensure_ascii=False)
        for secret in (DetailedTransport.SECRET, "=IMPORTRANGE", "SpreadsheetApp", "stringValue"):
            self.assertNotIn(secret, saved)

    def test_unknown_parent_keeps_other_refs_in_same_script(self):
        # 親種別が確定しないスクリプトでも，取得全体を失敗させず，
        # 未解決の親への辺と通常の参照を同じスクリプトから残す．
        transport = DetailedTransport()
        result = inventory.collect_inventory(transport, [], executions=False, now=NOW, gas_ids=["script-bound-outside"])
        checks = {c["id"]: c["status"] for c in result["relationChecks"] if c["kind"] == "script"}
        self.assertEqual(checks.get("script-bound-outside"), "ok")
        self.assertTrue(result["source"]["contentFetched"])
        self.assertTrue(result["source"]["contentParsed"])
        self.assertEqual(result["summary"]["relation_failed"], 0)
        expected = [
            _edge("script", "script-bound-outside", "boundTo", "unknown", "outside-1", False),
            _edge("script", "script-bound-outside", "event.source", "unknown", "outside-1", False, line=1),
            _edge("script", "script-bound-outside", "openById", "spreadsheet", DetailedTransport.BOOK, True, line=2),
            _edge("script", "script-bound-outside", "event.range", "unknown", "outside-1", False, line=3),
            _edge("script", "script-bound-outside", "readCandidate", "unknown", "outside-1", False, line=3),
        ]
        for edge in expected:
            self.assertIn(edge, result["relations"])
        urls = [url for url, _params in transport.calls]
        self.assertEqual(sum(url.endswith("/projects/script-bound-outside/content") for url in urls), 1)

    def test_relations_script_id_and_structure_never_fetch_source(self):
        transport = DetailedTransport()
        with tempfile.TemporaryDirectory() as folder:
            structure = Path(folder) / "structure.json"
            structure.write_text(json.dumps(_structure_document()), encoding="utf-8")
            result = inventory.collect_inventory(
                transport, ["script-bound"], executions=False, now=NOW, relations=True, structure_jsons=[structure]
            )
        urls = [url for url, _params in transport.calls]
        self.assertFalse(any("/content" in url for url in urls))
        self.assertFalse(any("forms.googleapis.com" in url for url in urls))
        self.assertFalse(any("sheets.googleapis.com" in url for url in urls))
        self.assertNotIn("openById", [edge["relation"] for edge in result["relations"]])
        self.assertFalse(result["source"]["contentFetched"])
        self.assertIn("セル値とソースは取得しません", result["source"]["note"])
        self.assertIn("構造JSONから参照を抽出しました", result["source"]["note"])
        # 親IDの照合と構造JSONの抽出は残る．
        self.assertIn(_edge("script", "script-bound", "boundTo", "spreadsheet", "sheet-a"), result["relations"])
        self.assertTrue(
            any(edge["fromId"] is None and edge["toId"] == "unfollowedBook1234567890" for edge in result["relations"])
        )
        self.assertNotIn(DetailedTransport.SECRET, json.dumps(result, ensure_ascii=False))


class LazyModuleIntegrationTest(unittest.TestCase):
    def test_fetch_and_structure_modules_are_imported_lazily(self):
        fetch_module = ModuleType("spsheet_auto.inventory_fetch")
        fetch_module.fetch_links = lambda *_a, **_k: [_edge("form", "form-a", "linkedScript", "script", "script-bound")]
        links_module = ModuleType("spsheet_auto.inventory_links")
        links_module.structure_links = lambda _p: [
            _edge("spreadsheet", "sheet-a", "importsScript", "script", "script-bound")
        ]
        candidates_module = ModuleType("spsheet_auto.inventory_candidates")
        candidates_module.collect_candidates = lambda _t, _n: {"status": "ok"}
        fakes = {
            "spsheet_auto.inventory_fetch": fetch_module,
            "spsheet_auto.inventory_links": links_module,
            "spsheet_auto.inventory_candidates": candidates_module,
        }
        with patch.dict(sys.modules, fakes):
            with tempfile.TemporaryDirectory() as folder:
                structure = Path(folder) / "structure.json"
                structure.write_text("{}", encoding="utf-8")
                result = inventory.collect_inventory(
                    FakeTransport(),
                    [],
                    executions=True,
                    now=NOW,
                    form_ids=["form-a"],
                    structure_jsons=[structure],
                    candidate_pages=1,
                )
        relations = {(e["fromKind"], e["fromId"], e["relation"]) for e in result["relations"]}
        self.assertIn(("form", "form-a", "linkedScript"), relations)
        self.assertIn(("spreadsheet", "sheet-a", "importsScript"), relations)
        self.assertEqual(result["scriptCandidates"], {"status": "ok"})


class CandidatePagesTest(unittest.TestCase):
    def test_not_stored_by_default(self):
        result = inventory.collect_inventory(FakeTransport(), [], executions=False, now=NOW)
        self.assertNotIn("scriptCandidates", result)
        self.assertIsNone(inventory.build_parser().parse_args([]).candidate_pages)

    def test_stored_only_when_specified(self):
        seen = []

        def fake_candidates(_transport, pages):
            seen.append(pages)
            return {"status": "ok", "candidates": [{"scriptId": "synthetic-candidate"}]}

        with patch.object(inventory, "_collect_candidates", fake_candidates):
            result = inventory.collect_inventory(
                FakeTransport(), ["script-bound"], executions=True, now=NOW, candidate_pages=2
            )
        self.assertEqual(seen, [2])
        self.assertEqual(result["scriptCandidates"]["candidates"], [{"scriptId": "synthetic-candidate"}])
        self.assertEqual(result["summary"]["candidate_pages"], 2)
        self.assertEqual(result["summary"]["script_candidates_status"], "ok")
        self.assertEqual(result["summary"]["script_candidates_failed"], 0)
        # relationsを含まないためフォーム列挙はしない．
        self.assertNotIn("forms", result)

    def test_partial_and_failed_statuses_are_recorded(self):
        with patch.object(inventory, "_collect_candidates", lambda _t, _n: {"status": "partial", "candidates": []}):
            result = inventory.collect_inventory(FakeTransport(), [], executions=True, now=NOW, candidate_pages=1)
        self.assertEqual(result["scriptCandidates"]["status"], "partial")
        self.assertEqual(result["summary"]["script_candidates_failed"], 1)

        def broken(_transport, _pages):
            raise inventory.InventoryError("synthetic-secret-candidates", 503)

        with patch.object(inventory, "_collect_candidates", broken):
            result = inventory.collect_inventory(FakeTransport(), [], executions=True, now=NOW, candidate_pages=1)
        self.assertEqual(result["scriptCandidates"], {"status": "failed", "error": {"httpStatus": 503}})
        self.assertNotIn("synthetic-secret-candidates", json.dumps(result, ensure_ascii=False))

    def test_range_and_without_executions_are_rejected_before_api(self):
        transport = FakeTransport()
        for pages in (0, 101):
            with self.assertRaises(ValueError):
                inventory.collect_inventory(transport, [], executions=True, now=NOW, candidate_pages=pages)
        with self.assertRaises(ValueError):
            inventory.collect_inventory(FakeTransport(), [], executions=False, now=NOW, candidate_pages=1)
        self.assertEqual(transport.calls, [])

    def test_main_partial_candidates_saves_and_exits_1(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stderr = StringIO()
            with patch.object(inventory, "_collect_candidates", lambda _t, _n: {"status": "failed", "candidates": []}):
                with redirect_stdout(StringIO()), redirect_stderr(stderr):
                    code = inventory.main(
                        ["--script-id", "script-bound", "--candidate-pages", "3", "--output", str(output)],
                        credentials_loader=lambda *_a, **_k: object(),
                        transport_factory=lambda _c: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 1)
            self.assertIn("スクリプト候補", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["scriptCandidates"]["status"], "failed")

    def test_main_rejects_candidate_pages_with_without_executions_before_login(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--candidate-pages", "1", "--without-executions", "--output", str(output)],
                    credentials_loader=lambda *_a, **_k: self.fail("must not log in"),
                    transport_factory=lambda _c: self.fail("must not enumerate"),
                    now=NOW,
                )
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())


class FakeResponse:
    def __init__(self, status_code, payload=None, *, invalid_json=False):
        self.status_code = status_code
        self._payload = payload
        self._invalid_json = invalid_json

    def json(self):
        if self._invalid_json:
            raise ValueError("synthetic-secret")
        return self._payload


class FakeSession:
    def __init__(self, results):
        self._results = list(results)
        self.calls = []
        self.closed = False

    def get(self, url, *, params, timeout, allow_redirects):
        self.calls.append((url, params, timeout, allow_redirects))
        result = self._results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def close(self):
        self.closed = True


class FakeOAuthCredentials:
    """合成OAuth資格情報．Googleへは接続しない．"""

    def __init__(self, granted_scopes, *, valid=True, expired=False):
        self.scopes = list(inventory.SCOPES)
        self.granted_scopes = granted_scopes
        self.valid = valid
        self.expired = expired
        self.refresh_token = "synthetic-refresh"
        self.refreshed = False
        self.on_refresh = None

    def refresh(self, request=None):
        self.refreshed = True
        self.valid = True
        self.expired = False
        if self.on_refresh is not None:
            self.on_refresh(self)

    def to_json(self):
        return '{"token": "saved-token"}'


class AuthorizedTransportTest(unittest.TestCase):
    def test_scopes_do_not_include_drive_content(self):
        self.assertIn("https://www.googleapis.com/auth/drive.metadata.readonly", inventory.SCOPES)
        self.assertNotIn("https://www.googleapis.com/auth/drive.readonly", inventory.SCOPES)
        self.assertNotIn("https://www.googleapis.com/auth/drive", inventory.SCOPES)

    def test_retries_transient_statuses_through_session(self):
        session = FakeSession([FakeResponse(429), FakeResponse(503), FakeResponse(200, {"ok": True})])

        sleeps = []
        transport = inventory.AuthorizedTransport(object(), session=session, sleep=sleeps.append)
        self.assertEqual(transport.get_json("https://example.invalid/x", {"a": "1"}), {"ok": True})
        self.assertEqual(len(session.calls), 3)
        self.assertEqual([int(wait) for wait in sleeps], [1, 2])
        self.assertEqual(session.calls[0][1], {"a": "1"})
        self.assertFalse(session.calls[0][3])
        transport.close()
        self.assertTrue(session.closed)

    def test_retries_connection_errors(self):
        from requests.exceptions import ConnectionError as RequestsConnectionError

        session = FakeSession([RequestsConnectionError("synthetic-secret"), FakeResponse(200, {"ok": True})])
        sleeps = []
        transport = inventory.AuthorizedTransport(object(), session=session, sleep=sleeps.append)
        self.assertEqual(transport.get_json("https://example.invalid/x", {}), {"ok": True})
        self.assertEqual([int(wait) for wait in sleeps], [1])

    def test_rate_limit_outlasts_the_quota_window(self):
        session = FakeSession([FakeResponse(429)] * 20)
        sleeps = []
        transport = inventory.AuthorizedTransport(object(), session=session, sleep=sleeps.append)
        with self.assertRaises(inventory.InventoryError) as caught:
            transport.get_json("https://example.invalid/x", {})
        self.assertEqual(caught.exception.status, 429)
        self.assertGreaterEqual(sum(sleeps), 60)

    def test_read_timeout_is_not_repeated_for_every_retry(self):
        from requests.exceptions import ReadTimeout

        session = FakeSession([ReadTimeout("synthetic-secret")] * 20)
        transport = inventory.AuthorizedTransport(object(), session=session, sleep=lambda _: None)
        with self.assertRaises(inventory.InventoryError):
            transport.get_json("https://example.invalid/x", {})
        self.assertEqual(len(session.calls), 2)

    def test_a_slow_sheet_failure_is_left_to_the_caller_to_split(self):
        def requests_made(seconds, url):
            clock = iter(range(0, 10_000, seconds))
            session = FakeSession([FakeResponse(504)] * 20)
            transport = inventory.AuthorizedTransport(
                object(), session=session, sleep=lambda _: None, clock=lambda: next(clock)
            )
            with self.assertRaises(inventory.InventoryError) as caught:
                transport.get_json(url, {})
            self.assertEqual(caught.exception.code, 504)
            return len(session.calls)

        sheet = "https://sheets.googleapis.com/v4/spreadsheets/x"
        self.assertEqual(requests_made(180, sheet), 1)
        self.assertEqual(requests_made(1, sheet), 4)
        self.assertEqual(requests_made(180, "https://www.googleapis.com/drive/v3/files"), 4)

    def test_a_target_over_the_time_limit_fails_and_the_rest_continue(self):
        clock = iter(range(0, 1_000_000, 200))
        ok, slow = FakeResponse(200, {"ok": True}), FakeResponse(504)
        # sheet-aは応答がないまま上限に達する．sheet-bは遅くても応答が返るので，最後まで読む．
        session = FakeSession([slow] * 5 + [slow, slow, slow, ok] * 5 + [ok] * 20)
        transport = inventory.AuthorizedTransport(object(), session=session, clock=lambda: next(clock))
        listing = FakeTransport()

        class Combined:
            begin_target = staticmethod(transport.begin_target)
            get_json = staticmethod(listing.get_json)

        def fetch(_transport, kind, ident, **_options):
            fetched.append(ident)
            for _ in range(20):
                try:
                    transport.get_json("https://sheets.googleapis.com/v4/x", {})
                except inventory.InventoryError as exc:
                    if exc.status != 504:
                        raise
            return []

        def collect(previous=None):
            fetched.clear()
            with patch.object(inventory, "_fetch_links", fetch):
                result = inventory.collect_inventory(
                    Combined(), [], executions=False, now=NOW, sheet_ids=["sheet-a", "sheet-b"], previous=previous
                )
            return result, {check["id"]: check for check in result["relationChecks"] if check["kind"] == "spreadsheet"}

        fetched = []
        first, checks = collect()
        self.assertEqual((checks["sheet-a"]["status"], checks["sheet-a"]["reason"]), ("failed", "time_limit"))
        self.assertEqual(checks["sheet-b"]["status"], "ok")
        _, checks = collect(first)
        self.assertEqual(checks["sheet-a"]["status"], "ok")
        self.assertIn("sheet-a", fetched)

    def test_waiting_names_the_unfinished_target_while_others_finish(self):
        reported, calls = threading.Event(), []
        self.addCleanup(reported.set)

        def progress(kind, page, count):
            calls.append((kind, page if kind == "running" else (page, count)))
            if kind == "running":
                reported.set()

        def fetch(_transport, kind, ident, **_options):
            if ident == "sheet-a":
                self.assertTrue(reported.wait(10))
            return []

        with patch.object(inventory, "_fetch_links", fetch), patch.object(inventory, "RUNNING_SECONDS", 0):
            inventory.collect_inventory(
                FakeTransport(),
                [],
                executions=False,
                now=NOW,
                sheet_ids=["sheet-a", "sheet-b"],
                workers=2,
                progress=progress,
            )
        details = [call for call in calls if call[0] in ("relation", "running")]
        self.assertIn(("relation", (1, 2)), details[: details.index(("relation", (2, 2)))])
        running = next(page for kind, page in details if kind == "running")
        self.assertEqual(len(running), 1)
        self.assertGreater(running[0][1], 0)

    def test_permanent_status_keeps_only_status(self):
        session = FakeSession([FakeResponse(403, {"error": "synthetic-secret"})])
        transport = inventory.AuthorizedTransport(object(), session=session, sleep=lambda _: None)
        with self.assertRaises(inventory.InventoryError) as caught:
            transport.get_json("https://example.invalid/x", {})
        self.assertEqual(caught.exception.status, 403)
        self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_invalid_json_is_an_inventory_error_without_body(self):
        session = FakeSession([FakeResponse(200, invalid_json=True)])
        transport = inventory.AuthorizedTransport(object(), session=session)
        with self.assertRaises(inventory.InventoryError) as caught:
            transport.get_json("https://example.invalid/x", {})
        self.assertIsNone(caught.exception.status)
        self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_save_private_text_replaces_symlink_itself(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            target = folder / "target.json"
            target.write_text("old-secret", encoding="utf-8")
            token = folder / "token.json"
            try:
                token.symlink_to(target)
            except OSError, NotImplementedError:
                self.skipTest("symlinkを作成できません")
            inventory.save_private_text(token, "new-secret")
            self.assertEqual(target.read_text(encoding="utf-8"), "old-secret")
            self.assertFalse(token.is_symlink())
            self.assertEqual(token.read_text(encoding="utf-8"), "new-secret")
            if os.name != "nt":
                self.assertEqual(token.stat().st_mode & 0o777, 0o600)

    def test_write_inventory_refuses_symlink_output(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            target = folder / "target.json"
            target.write_text("old-secret", encoding="utf-8")
            output = folder / "result.json"
            try:
                output.symlink_to(target)
            except OSError, NotImplementedError:
                self.skipTest("symlinkを作成できません")
            with self.assertRaises(ValueError):
                inventory.write_inventory({"format_version": 1}, output)
            self.assertEqual(target.read_text(encoding="utf-8"), "old-secret")

    def test_missing_oauth_client_is_an_inventory_error(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            with self.assertRaises(inventory.InventoryError):
                inventory.load_user_credentials(folder / "credentials.json", folder / "token.json")

    def test_write_inventory_rejects_outside_private_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            with private_dir(folder / "inventory"):
                with self.assertRaises(ValueError):
                    inventory.write_inventory({"format_version": 1}, folder / "result.json")
                self.assertFalse((folder / "result.json").exists())

    def test_main_rejects_output_outside_private_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            outside = folder / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with private_dir(folder / "inventory"):
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = inventory.main(
                        ["--output", str(outside)],
                        credentials_loader=lambda *_args, **_kwargs: object(),
                        transport_factory=lambda _credentials: FakeTransport(),
                        now=NOW,
                    )
            self.assertEqual(code, 1)
            self.assertIn("保存できませんでした", stderr.getvalue())
            self.assertFalse(outside.exists())

    def test_main_rejects_existing_explicit_output_before_login_and_api(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            output.write_text("old-result", encoding="utf-8")

            def no_login(*_args, **_kwargs):
                raise AssertionError("must check output before login")

            def no_transport(_credentials):
                raise AssertionError("must check output before API enumeration")

            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--output", str(output)], credentials_loader=no_login, transport_factory=no_transport, now=NOW
                )
            self.assertEqual(code, 1)
            self.assertIn("保存できませんでした", stderr.getvalue())
            self.assertEqual(output.read_text(encoding="utf-8"), "old-result")

    def test_main_rejects_invalid_output_before_login_and_api(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            outside = folder / "result.json"
            with private_dir(folder / "inventory"):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        ["--output", str(outside)],
                        credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                        transport_factory=lambda _credentials: self.fail("must not enumerate"),
                        now=NOW,
                    )
            self.assertEqual(code, 1)
            self.assertFalse(outside.exists())

    def test_main_default_output_collision_same_instant(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            stem = inventory.default_output_path(NOW).stem
            for _ in range(3):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        [],
                        credentials_loader=lambda *_args, **_kwargs: object(),
                        transport_factory=lambda _credentials: FakeTransport(),
                        now=NOW,
                    )
                self.assertEqual(code, 0)
            saved = sorted(Path(folder).glob("inventory-*.json"))
            self.assertEqual({path.name for path in saved}, {f"{stem}.json", f"{stem}-2.json", f"{stem}-3.json"})
            for path in saved:
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8"))["format_version"], inventory.FORMAT_VERSION
                )

    def test_fresh_default_output_path_numbers_from_original_stem(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            base = inventory.default_output_path(NOW)
            for suffix in ("", "-2", "-3"):
                base.with_name(f"{base.stem}{suffix}{base.suffix}").write_text("old", encoding="utf-8")
            fresh = inventory._fresh_default_output_path(NOW)
            self.assertEqual(fresh.name, f"{base.stem}-4{base.suffix}")
            for suffix in ("", "-2", "-3"):
                self.assertEqual((folder / f"{base.stem}{suffix}{base.suffix}").read_text(encoding="utf-8"), "old")
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            base = inventory.default_output_path(NOW)
            for suffix in ("", "-3"):
                base.with_name(f"{base.stem}{suffix}{base.suffix}").write_text("old", encoding="utf-8")
            self.assertEqual(inventory._fresh_default_output_path(NOW).name, f"{base.stem}-2{base.suffix}")

    def test_load_rejects_credential_paths_outside_private_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            with private_dir(folder / "inventory"):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json", folder / "inventory" / "token.json")
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "inventory" / "credentials.json", folder / "token.json")

    def test_missing_scopes_are_not_treated_as_granted(self):
        self.assertEqual(inventory.required_scopes(False), inventory.BASE_SCOPES)
        self.assertEqual(inventory.required_scopes(True), inventory.SCOPES)
        for credentials in (
            SimpleNamespace(scopes=None, granted_scopes=None),
            SimpleNamespace(scopes=[], granted_scopes=[]),
            # 明示的な空・部分許可は，要求範囲へのfallbackで通過させない．
            SimpleNamespace(scopes=inventory.SCOPES, granted_scopes=[]),
            SimpleNamespace(scopes=inventory.SCOPES, granted_scopes=""),
            SimpleNamespace(scopes=None, granted_scopes=[]),
            SimpleNamespace(scopes=inventory.SCOPES, granted_scopes=inventory.BASE_SCOPES),
            SimpleNamespace(scopes=inventory.SCOPES, granted_scopes=" ".join(inventory.BASE_SCOPES)),
            SimpleNamespace(scopes=inventory.BASE_SCOPES, granted_scopes=None),
        ):
            with self.assertRaises(inventory.InventoryError):
                inventory._require_scopes(credentials, inventory.SCOPES)
        inventory._require_scopes(SimpleNamespace(scopes=None, granted_scopes=inventory.SCOPES), inventory.SCOPES)
        # granted_scopesの省略（None・属性なし）は，同意し直しを避けるため
        # 要求・記録されたscopesで検証する．
        inventory._require_scopes(SimpleNamespace(scopes=inventory.SCOPES, granted_scopes=None), inventory.SCOPES)
        inventory._require_scopes(SimpleNamespace(scopes=inventory.SCOPES), inventory.SCOPES)
        inventory._require_scopes(
            SimpleNamespace(scopes=None, granted_scopes=" ".join(inventory.SCOPES)), inventory.SCOPES
        )
        inventory._require_scopes(
            SimpleNamespace(scopes=inventory.BASE_SCOPES, granted_scopes=None), inventory.BASE_SCOPES
        )

    def test_require_scopes_matches_installed_google_auth_shape(self):
        from google.oauth2.credentials import Credentials as GoogleCredentials

        inventory._require_scopes(
            GoogleCredentials("synthetic-token", scopes=list(inventory.SCOPES), granted_scopes=None), inventory.SCOPES
        )
        inventory._require_scopes(
            GoogleCredentials(
                "synthetic-token", scopes=list(inventory.SCOPES), granted_scopes=" ".join(inventory.SCOPES)
            ),
            inventory.SCOPES,
        )
        for granted in ([], list(inventory.BASE_SCOPES)):
            with self.assertRaises(inventory.InventoryError):
                inventory._require_scopes(
                    GoogleCredentials("synthetic-token", scopes=list(inventory.SCOPES), granted_scopes=granted),
                    inventory.SCOPES,
                )

    def test_initial_consent_is_verified_before_saving(self):
        for granted, should_save in (
            (inventory.BASE_SCOPES, False),
            ([], False),
            ("", False),
            (inventory.SCOPES, True),
            (None, True),
            (" ".join(inventory.SCOPES), True),
        ):
            with self.subTest(should_save=should_save), tempfile.TemporaryDirectory() as folder, private_dir(folder):
                folder = Path(folder)
                (folder / "credentials.json").write_text("{}", encoding="utf-8")
                fake = FakeOAuthCredentials(granted)
                flow = SimpleNamespace(run_local_server=lambda port=0: fake)
                with patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file", return_value=flow):
                    if should_save:
                        loaded = inventory.load_user_credentials(folder / "credentials.json", folder / "token.json")
                        self.assertIs(loaded, fake)
                        self.assertEqual(
                            (folder / "token.json").read_text(encoding="utf-8"), '{"token": "saved-token"}'
                        )
                    else:
                        with self.assertRaises(inventory.InventoryError):
                            inventory.load_user_credentials(folder / "credentials.json", folder / "token.json")
                        self.assertFalse((folder / "token.json").exists())

    def test_reloaded_insufficient_token_is_not_refreshed_or_overwritten(self):
        for granted in (inventory.BASE_SCOPES, [], ""):
            with self.subTest(granted=granted), tempfile.TemporaryDirectory() as folder, private_dir(folder):
                folder = Path(folder)
                token = folder / "token.json"
                token.write_text("original-token", encoding="utf-8")
                fake = FakeOAuthCredentials(granted, valid=False, expired=True)
                with patch("google.oauth2.credentials.Credentials.from_authorized_user_file", return_value=fake):
                    with self.assertRaises(inventory.InventoryError):
                        inventory.load_user_credentials(folder / "credentials.json", token)
                self.assertFalse(fake.refreshed)
                self.assertEqual(token.read_text(encoding="utf-8"), "original-token")

    def test_refreshed_token_is_verified_before_saving(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(inventory.SCOPES, valid=False, expired=True)
            fake.on_refresh = lambda credentials: setattr(credentials, "granted_scopes", list(inventory.BASE_SCOPES))
            with patch("google.oauth2.credentials.Credentials.from_authorized_user_file", return_value=fake):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json", token)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), "original-token")
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(inventory.SCOPES, valid=False, expired=True)
            with patch("google.oauth2.credentials.Credentials.from_authorized_user_file", return_value=fake):
                loaded = inventory.load_user_credentials(folder / "credentials.json", token)
            self.assertIs(loaded, fake)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), '{"token": "saved-token"}')
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(inventory.SCOPES, valid=False, expired=True)
            fake.on_refresh = lambda credentials: setattr(credentials, "granted_scopes", [])
            with patch("google.oauth2.credentials.Credentials.from_authorized_user_file", return_value=fake):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json", token)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), "original-token")
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(None, valid=False, expired=True)
            with patch("google.oauth2.credentials.Credentials.from_authorized_user_file", return_value=fake):
                loaded = inventory.load_user_credentials(folder / "credentials.json", token)
            self.assertIs(loaded, fake)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), '{"token": "saved-token"}')

    def test_token_file_scopes_are_verified_as_recorded(self):
        def token_file(folder, scopes=None):
            info = {
                "token": "synthetic-token",
                "refresh_token": "synthetic-refresh",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "synthetic-client",
                "client_secret": "synthetic-secret",
                "expiry": "2999-01-01T00:00:00Z",
            }
            if scopes is not None:
                info["scopes"] = scopes
            path = Path(folder) / "token.json"
            path.write_text(json.dumps(info), encoding="utf-8")
            return path

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            for recorded in (None, [], list(inventory.BASE_SCOPES)):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json", token_file(folder, recorded))
            credentials = inventory.load_user_credentials(
                folder / "credentials.json", token_file(folder, list(inventory.SCOPES))
            )
            self.assertEqual(credentials.token, "synthetic-token")


def _answers(values):
    remaining = iter(values)
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return next(remaining)

    return ask, prompts


class InteractiveTest(unittest.TestCase):
    def test_interactive_answers_are_applied_and_saved(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            seen = {}

            def loader(_credentials, _token, *, scopes):
                seen["scopes"] = scopes
                return object()

            ask, _prompts = _answers(["", "script-bound", "", "", "", "y"])
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    [],
                    credentials_loader=loader,
                    transport_factory=lambda _credentials: FakeTransport(),
                    now=NOW,
                    input_fn=ask,
                )
            self.assertEqual(code, 0)
            self.assertEqual(seen["scopes"], inventory.SCOPES)
            shown = stdout.getvalue()
            self.assertIn("ページ", shown)
            self.assertNotIn("Alpha sheet", shown)
            self.assertNotIn("sheet-a", shown)
            self.assertNotIn("script-bound", shown)
            saved_files = list(Path(folder).glob("inventory-*.json"))
            self.assertEqual(len(saved_files), 1)
            saved = json.loads(saved_files[0].read_text(encoding="utf-8"))
            self.assertEqual(saved["scriptProjects"][0]["scriptId"], "script-bound")

    def test_interactive_without_executions_uses_base_scopes(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            seen = {}

            def loader(_credentials, _token, *, scopes):
                seen["scopes"] = scopes
                return object()

            transport = FakeTransport()
            ask, _prompts = _answers(["", "script-standalone", "", "n", "", "y"])
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    [],
                    credentials_loader=loader,
                    transport_factory=lambda _credentials: transport,
                    now=NOW,
                    input_fn=ask,
                )
            self.assertEqual(code, 0)
            self.assertEqual(seen["scopes"], inventory.BASE_SCOPES)
            self.assertFalse(any("metrics" in url or "processes" in url for url, _ in transport.calls))
            saved = json.loads(next(Path(folder).glob("inventory-*.json")).read_text(encoding="utf-8"))
            self.assertEqual(saved["scriptProjects"][0]["executions"], {"metrics": None, "processes": None})

    def test_interactive_missing_credentials_stops_without_prompting(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            ask, prompts = _answers([])
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    [],
                    credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                    transport_factory=lambda _credentials: self.fail("must not enumerate"),
                    now=NOW,
                    input_fn=ask,
                )
            self.assertEqual(code, 1)
            self.assertEqual(prompts, [])
            self.assertIn("credentials.json", stdout.getvalue() + stderr.getvalue())
            self.assertEqual(list(Path(folder).glob("inventory-*.json")), [])

    def test_interactive_cancel_at_confirmation_saves_nothing(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            ask, _prompts = _answers(["", "", "", "y", "", "n"])
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    [],
                    credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                    transport_factory=lambda _credentials: self.fail("must not enumerate"),
                    now=NOW,
                    input_fn=ask,
                )
            self.assertEqual(code, 1)
            self.assertEqual(list(Path(folder).glob("inventory-*.json")), [])

    def test_interactive_eof_aborts_without_saving(self):
        def ask(_prompt):
            raise EOFError

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    [],
                    credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                    transport_factory=lambda _credentials: self.fail("must not enumerate"),
                    now=NOW,
                    input_fn=ask,
                )
            self.assertEqual(code, 1)
            self.assertEqual(list(Path(folder).glob("inventory-*.json")), [])

    def test_progress_reports_pages_and_projects(self):
        calls = []
        inventory.collect_inventory(
            FakeTransport(), ["script-bound"], now=NOW, progress=lambda *args: calls.append(args)
        )
        self.assertIn(("spreadsheet", 1, 1), calls)
        self.assertIn(("spreadsheet", 2, 2), calls)
        self.assertIn(("script", 1, 2), calls)
        self.assertIn(("project", 1, 1), calls)

    def test_keyboard_interrupt_saves_nothing(self):
        class InterruptingTransport:
            def get_json(self, _url, _params):
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: InterruptingTransport(),
                    now=NOW,
                )
            self.assertEqual(code, 130)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
