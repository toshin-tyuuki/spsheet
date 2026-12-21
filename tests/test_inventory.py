"""棚卸しコマンドの合成モック試験．Googleへは接続しない．"""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
import json
import os
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from spsheet_auto import inventory


@contextmanager
def private_dir(folder):
    with patch.object(inventory, "default_inventory_dir", lambda: Path(folder)):
        yield Path(folder)


SHEET_A = {"id": "sheet-a", "name": "Alpha sheet", "mimeType": inventory.SPREADSHEET_MIME,
           "parents": ["folder-1"], "createdTime": "2026-01-01T00:00:00Z",
           "modifiedTime": "2026-02-01T00:00:00Z", "trashed": False}
SHEET_B = {"id": "sheet-b", "name": "Beta sheet", "mimeType": inventory.SPREADSHEET_MIME,
           "parents": [], "driveId": "drive-1",
           "createdTime": "2026-01-02T00:00:00Z", "modifiedTime": "2026-02-02T00:00:00Z"}
STANDALONE_FILE = {"id": "script-standalone", "name": "Standalone job",
                   "mimeType": inventory.SCRIPT_MIME, "parents": ["folder-2"]}
ORPHAN_FILE = {"id": "script-orphan", "name": "Orphan job",
               "mimeType": inventory.SCRIPT_MIME, "parents": []}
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
                    return {"files": [SHEET_B, {"id": "broken", "mimeType": "text/plain"}],
                            "nextPageToken": "sheets-2",
                            "incompleteSearch": self.incomplete_search}
                return {"files": [dict(SHEET_B, name="Beta duplicate"), SHEET_A]}
            return {"files": [ORPHAN_FILE, STANDALONE_FILE]}
        if "processes:listScriptProcesses" in url:
            if params["scriptId"] == "script-bound":
                return {"nextPageToken": "more", "processes": [
                    {"processStatus": "COMPLETED", "processType": "TIME_DRIVEN",
                     "startTime": "2026-12-18T00:00:00Z", "functionName": "synthetic"},
                    {"processStatus": "FAILED", "processType": "EDITOR",
                     "startTime": "2026-12-19T00:00:00Z"}]}
            return {"processes": []}
        if url.endswith("/metrics"):
            script_id = url.split("/projects/")[1].split("/")[0]
            if script_id == "script-bound":
                return {
                    "totalExecutions": [{"value": "3", "endTime": "2026-12-19T00:00:00Z"},
                                        {"value": 2, "endTime": "2026-12-18T00:00:00Z"},
                                        {"value": "bad"}],
                    "failedExecutions": [{"value": "1"}],
                    "activeUsers": [{"value": "2"}, {"value": "1"}]}
            raise inventory.InventoryError("synthetic", 403)
        script_id = url.rsplit("/projects/", 1)[1]
        if script_id == "script-bound":
            return {"scriptId": script_id, "title": "Bound job", "parentId": "sheet-a",
                    "createTime": "2026-01-01T00:00:00Z", "updateTime": "2026-03-01T00:00:00Z",
                    "creator": {"email": "synthetic@example.invalid"}}
        if script_id == "script-standalone":
            return {"scriptId": script_id, "title": "Standalone job"}
        raise inventory.InventoryError("synthetic", 404)


class InventoryTest(unittest.TestCase):
    def test_drive_listing_includes_shared_drives_and_deduplicates(self):
        transport = FakeTransport()
        result = inventory.collect_inventory(
            transport, ["script-bound", "script-standalone", "script-missing"], now=NOW)
        self.assertEqual([entry["id"] for entry in result["spreadsheets"]],
                         ["sheet-a", "sheet-b"])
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
                    now=NOW)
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
                    now=NOW)
            self.assertEqual(code, 1)
            self.assertIn("実行状況の一部", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["execution_metric_failures"], 1)
            self.assertEqual(saved["summary"]["execution_process_failures"], 0)
            standalone = saved["scriptProjects"][0]
            self.assertEqual(standalone["executions"]["metrics"],
                             {"error": {"endpoint": "projects.getMetrics", "httpStatus": 403}})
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
                    now=NOW)
            self.assertEqual(code, 1)
            self.assertIn("実行状況の一部", stderr.getvalue())
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["execution_metric_failures"], 0)
            self.assertEqual(saved["summary"]["execution_process_failures"], 1)
            bound = saved["scriptProjects"][0]
            self.assertEqual(bound["executions"]["metrics"]["totalExecutions"], 5)
            self.assertEqual(bound["executions"]["processes"],
                             {"error": {"endpoint": "processes.listScriptProcesses",
                                        "httpStatus": 503}})

    def test_main_without_executions_succeeds_without_execution_calls(self):
        transport = FakeTransport()
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    ["--script-id", "script-standalone", "--without-executions",
                     "--output", str(output)],
                    credentials_loader=lambda *_args, **_kwargs: object(),
                    transport_factory=lambda _credentials: transport,
                    now=NOW)
            self.assertEqual(code, 0)
            self.assertNotIn("実行状況の一部", stderr.getvalue())
            self.assertFalse(any("metrics" in url or "processes" in url
                                 for url, _ in transport.calls))
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(saved["summary"]["execution_metric_failures"], 0)
            self.assertEqual(saved["summary"]["execution_process_failures"], 0)
            self.assertEqual(saved["scriptProjects"][0]["executions"],
                             {"metrics": None, "processes": None})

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
            FakeTransport(), ["script-bound", "script-standalone", "script-missing"],
            now=NOW)
        bound, standalone, missing = result["scriptProjects"]
        self.assertEqual(bound["parentKind"], "bound")
        self.assertEqual(bound["parentSpreadsheet"]["id"], "sheet-a")
        self.assertIsNone(bound["driveFile"])
        self.assertEqual(bound["executions"]["metrics"], {
            "granularity": "DAILY", "totalExecutions": 5, "failedExecutions": 1,
            "activeUserDays": 3, "latestEndTime": "2026-12-19T00:00:00Z"})
        self.assertEqual(bound["executions"]["processes"]["statuses"],
                         {"COMPLETED": 1, "FAILED": 1})
        self.assertTrue(bound["executions"]["processes"]["hasNextPage"])
        self.assertEqual(bound["executions"]["processes"]["latestStartTime"],
                         "2026-12-19T00:00:00Z")
        self.assertEqual(standalone["parentKind"], "standalone")
        self.assertEqual(standalone["driveFile"]["id"], "script-standalone")
        self.assertEqual(standalone["executions"]["metrics"],
                         {"error": {"endpoint": "projects.getMetrics", "httpStatus": 403}})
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
        result = inventory.collect_inventory(
            transport, ["script-bound"], executions=False, now=NOW)
        self.assertEqual(result["scriptProjects"][0]["executions"],
                         {"metrics": None, "processes": None})
        self.assertEqual(result["summary"]["execution_metric_failures"], 0)
        self.assertEqual(result["summary"]["execution_process_failures"], 0)
        self.assertFalse(any("metrics" in url or "processes" in url
                             for url, _ in transport.calls))

    def test_script_id_parsing_deduplicates_and_rejects_bad_values(self):
        with tempfile.TemporaryDirectory() as folder:
            listing = Path(folder) / "ids.txt"
            listing.write_text("# comment\nscript-b\n\nscript-a\nscript-b\n",
                               encoding="utf-8")
            self.assertEqual(
                inventory.parse_script_ids(["script-a"], [listing]),
                ["script-a", "script-b"])
            with self.assertRaises(ValueError):
                inventory.parse_script_ids(["bad id"])

    def test_write_inventory_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            output = Path(folder) / "result.json"
            inventory.write_inventory({"format_version": 1}, output)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")),
                             {"format_version": 1})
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
                    now=NOW)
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
                    now=NOW)
            self.assertEqual(code, 1)
            self.assertFalse(output.exists())

    def test_default_output_is_in_private_inventory_folder(self):
        output = inventory.default_output_path(NOW)
        self.assertEqual(output.parent.name, "inventory")
        self.assertEqual(output.parent.parent.name, ".spsheet-auto")
        self.assertTrue(output.name.startswith("inventory-"))
        self.assertTrue(output.name.endswith(".json"))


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
        self.assertIn("https://www.googleapis.com/auth/drive.metadata.readonly",
                      inventory.SCOPES)
        self.assertNotIn("https://www.googleapis.com/auth/drive.readonly", inventory.SCOPES)
        self.assertNotIn("https://www.googleapis.com/auth/drive", inventory.SCOPES)
    def test_retries_transient_statuses_through_session(self):
        session = FakeSession([
            FakeResponse(429), FakeResponse(503), FakeResponse(200, {"ok": True})])

        sleeps = []
        transport = inventory.AuthorizedTransport(
            object(), session=session, sleep=sleeps.append)
        self.assertEqual(
            transport.get_json("https://example.invalid/x", {"a": "1"}), {"ok": True})
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(sleeps, [1, 2])
        self.assertEqual(session.calls[0][1], {"a": "1"})
        self.assertFalse(session.calls[0][3])
        transport.close()
        self.assertTrue(session.closed)

    def test_retries_connection_errors(self):
        from requests.exceptions import ConnectionError as RequestsConnectionError
        session = FakeSession([
            RequestsConnectionError("synthetic-secret"), FakeResponse(200, {"ok": True})])
        sleeps = []
        transport = inventory.AuthorizedTransport(
            object(), session=session, sleep=sleeps.append)
        self.assertEqual(transport.get_json("https://example.invalid/x", {}), {"ok": True})
        self.assertEqual(sleeps, [1])

    def test_permanent_status_keeps_only_status(self):
        session = FakeSession([FakeResponse(403, {"error": "synthetic-secret"})])
        transport = inventory.AuthorizedTransport(
            object(), session=session, sleep=lambda _: None)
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
            except (OSError, NotImplementedError):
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
            except (OSError, NotImplementedError):
                self.skipTest("symlinkを作成できません")
            with self.assertRaises(ValueError):
                inventory.write_inventory({"format_version": 1}, output)
            self.assertEqual(target.read_text(encoding="utf-8"), "old-secret")

    def test_missing_oauth_client_is_an_inventory_error(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            with self.assertRaises(inventory.InventoryError):
                inventory.load_user_credentials(folder / "credentials.json",
                                                folder / "token.json")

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
                        now=NOW)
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
                    ["--output", str(output)],
                    credentials_loader=no_login,
                    transport_factory=no_transport,
                    now=NOW)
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
                        now=NOW)
            self.assertEqual(code, 1)
            self.assertFalse(outside.exists())

    def test_main_default_output_collision_same_instant(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            stem = inventory.default_output_path(NOW).stem
            for _ in range(3):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        [], credentials_loader=lambda *_args, **_kwargs: object(),
                        transport_factory=lambda _credentials: FakeTransport(), now=NOW)
                self.assertEqual(code, 0)
            saved = sorted(Path(folder).glob("inventory-*.json"))
            self.assertEqual({path.name for path in saved},
                             {f"{stem}.json", f"{stem}-2.json", f"{stem}-3.json"})
            for path in saved:
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["format_version"],
                                 inventory.FORMAT_VERSION)

    def test_fresh_default_output_path_numbers_from_original_stem(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            base = inventory.default_output_path(NOW)
            for suffix in ("", "-2", "-3"):
                base.with_name(f"{base.stem}{suffix}{base.suffix}").write_text(
                    "old", encoding="utf-8")
            fresh = inventory._fresh_default_output_path(NOW)
            self.assertEqual(fresh.name, f"{base.stem}-4{base.suffix}")
            for suffix in ("", "-2", "-3"):
                self.assertEqual(
                    (folder / f"{base.stem}{suffix}{base.suffix}").read_text(
                        encoding="utf-8"), "old")
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            base = inventory.default_output_path(NOW)
            for suffix in ("", "-3"):
                base.with_name(f"{base.stem}{suffix}{base.suffix}").write_text(
                    "old", encoding="utf-8")
            self.assertEqual(inventory._fresh_default_output_path(NOW).name,
                             f"{base.stem}-2{base.suffix}")

    def test_load_rejects_credential_paths_outside_private_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            with private_dir(folder / "inventory"):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json",
                                                    folder / "inventory" / "token.json")
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "inventory" / "credentials.json",
                                                    folder / "token.json")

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
                SimpleNamespace(scopes=inventory.SCOPES,
                                granted_scopes=" ".join(inventory.BASE_SCOPES)),
                SimpleNamespace(scopes=inventory.BASE_SCOPES, granted_scopes=None)):
            with self.assertRaises(inventory.InventoryError):
                inventory._require_scopes(credentials, inventory.SCOPES)
        inventory._require_scopes(
            SimpleNamespace(scopes=None, granted_scopes=inventory.SCOPES), inventory.SCOPES)
        # granted_scopesの省略（None・属性なし）は，同意し直しを避けるため
        # 要求・記録されたscopesで検証する．
        inventory._require_scopes(
            SimpleNamespace(scopes=inventory.SCOPES, granted_scopes=None), inventory.SCOPES)
        inventory._require_scopes(
            SimpleNamespace(scopes=inventory.SCOPES), inventory.SCOPES)
        inventory._require_scopes(
            SimpleNamespace(scopes=None, granted_scopes=" ".join(inventory.SCOPES)),
            inventory.SCOPES)
        inventory._require_scopes(
            SimpleNamespace(scopes=inventory.BASE_SCOPES, granted_scopes=None),
            inventory.BASE_SCOPES)

    def test_require_scopes_matches_installed_google_auth_shape(self):
        from google.oauth2.credentials import Credentials as GoogleCredentials
        inventory._require_scopes(
            GoogleCredentials("synthetic-token", scopes=list(inventory.SCOPES),
                              granted_scopes=None), inventory.SCOPES)
        inventory._require_scopes(
            GoogleCredentials("synthetic-token", scopes=list(inventory.SCOPES),
                              granted_scopes=" ".join(inventory.SCOPES)), inventory.SCOPES)
        for granted in ([], list(inventory.BASE_SCOPES)):
            with self.assertRaises(inventory.InventoryError):
                inventory._require_scopes(
                    GoogleCredentials("synthetic-token", scopes=list(inventory.SCOPES),
                                      granted_scopes=granted), inventory.SCOPES)

    def test_initial_consent_is_verified_before_saving(self):
        for granted, should_save in ((inventory.BASE_SCOPES, False),
                                     ([], False), ("", False),
                                     (inventory.SCOPES, True), (None, True),
                                     (" ".join(inventory.SCOPES), True)):
            with self.subTest(should_save=should_save), \
                    tempfile.TemporaryDirectory() as folder, private_dir(folder):
                folder = Path(folder)
                (folder / "credentials.json").write_text("{}", encoding="utf-8")
                fake = FakeOAuthCredentials(granted)
                flow = SimpleNamespace(run_local_server=lambda port=0: fake)
                with patch(
                        "google_auth_oauthlib.flow.InstalledAppFlow.from_client_secrets_file",
                        return_value=flow):
                    if should_save:
                        loaded = inventory.load_user_credentials(
                            folder / "credentials.json", folder / "token.json")
                        self.assertIs(loaded, fake)
                        self.assertEqual(
                            (folder / "token.json").read_text(encoding="utf-8"),
                            '{"token": "saved-token"}')
                    else:
                        with self.assertRaises(inventory.InventoryError):
                            inventory.load_user_credentials(
                                folder / "credentials.json", folder / "token.json")
                        self.assertFalse((folder / "token.json").exists())

    def test_reloaded_insufficient_token_is_not_refreshed_or_overwritten(self):
        for granted in (inventory.BASE_SCOPES, [], ""):
            with self.subTest(granted=granted), \
                    tempfile.TemporaryDirectory() as folder, private_dir(folder):
                folder = Path(folder)
                token = folder / "token.json"
                token.write_text("original-token", encoding="utf-8")
                fake = FakeOAuthCredentials(granted, valid=False, expired=True)
                with patch(
                        "google.oauth2.credentials.Credentials.from_authorized_user_file",
                        return_value=fake):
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
            fake.on_refresh = lambda credentials: setattr(
                credentials, "granted_scopes", list(inventory.BASE_SCOPES))
            with patch(
                    "google.oauth2.credentials.Credentials.from_authorized_user_file",
                    return_value=fake):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json", token)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), "original-token")
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(inventory.SCOPES, valid=False, expired=True)
            with patch(
                    "google.oauth2.credentials.Credentials.from_authorized_user_file",
                    return_value=fake):
                loaded = inventory.load_user_credentials(
                    folder / "credentials.json", token)
            self.assertIs(loaded, fake)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), '{"token": "saved-token"}')
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(inventory.SCOPES, valid=False, expired=True)
            fake.on_refresh = lambda credentials: setattr(credentials, "granted_scopes", [])
            with patch(
                    "google.oauth2.credentials.Credentials.from_authorized_user_file",
                    return_value=fake):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(folder / "credentials.json", token)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), "original-token")
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            token = folder / "token.json"
            token.write_text("original-token", encoding="utf-8")
            fake = FakeOAuthCredentials(None, valid=False, expired=True)
            with patch(
                    "google.oauth2.credentials.Credentials.from_authorized_user_file",
                    return_value=fake):
                loaded = inventory.load_user_credentials(
                    folder / "credentials.json", token)
            self.assertIs(loaded, fake)
            self.assertTrue(fake.refreshed)
            self.assertEqual(token.read_text(encoding="utf-8"), '{"token": "saved-token"}')

    def test_token_file_scopes_are_verified_as_recorded(self):
        def token_file(folder, scopes=None):
            info = {"token": "synthetic-token", "refresh_token": "synthetic-refresh",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "client_id": "synthetic-client", "client_secret": "synthetic-secret",
                    "expiry": "2999-01-01T00:00:00Z"}
            if scopes is not None:
                info["scopes"] = scopes
            path = Path(folder) / "token.json"
            path.write_text(json.dumps(info), encoding="utf-8")
            return path

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            folder = Path(folder)
            for recorded in (None, [], list(inventory.BASE_SCOPES)):
                with self.assertRaises(inventory.InventoryError):
                    inventory.load_user_credentials(
                        folder / "credentials.json", token_file(folder, recorded))
            credentials = inventory.load_user_credentials(
                folder / "credentials.json", token_file(folder, list(inventory.SCOPES)))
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

            ask, _prompts = _answers(["script-bound", "", "", "y"])
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    [], credentials_loader=loader,
                    transport_factory=lambda _credentials: FakeTransport(),
                    now=NOW, input_fn=ask)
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
            ask, _prompts = _answers(["script-standalone", "", "n", "y"])
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    [], credentials_loader=loader,
                    transport_factory=lambda _credentials: transport,
                    now=NOW, input_fn=ask)
            self.assertEqual(code, 0)
            self.assertEqual(seen["scopes"], inventory.BASE_SCOPES)
            self.assertFalse(any("metrics" in url or "processes" in url
                                 for url, _ in transport.calls))
            saved = json.loads(next(Path(folder).glob("inventory-*.json")).read_text(encoding="utf-8"))
            self.assertEqual(saved["scriptProjects"][0]["executions"],
                             {"metrics": None, "processes": None})

    def test_interactive_missing_credentials_stops_without_prompting(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            ask, prompts = _answers([])
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory.main(
                    [], credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                    transport_factory=lambda _credentials: self.fail("must not enumerate"),
                    now=NOW, input_fn=ask)
            self.assertEqual(code, 1)
            self.assertEqual(prompts, [])
            self.assertIn("credentials.json", stdout.getvalue() + stderr.getvalue())
            self.assertEqual(list(Path(folder).glob("inventory-*.json")), [])

    def test_interactive_cancel_at_confirmation_saves_nothing(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            ask, _prompts = _answers(["", "", "y", "n"])
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    [], credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                    transport_factory=lambda _credentials: self.fail("must not enumerate"),
                    now=NOW, input_fn=ask)
            self.assertEqual(code, 1)
            self.assertEqual(list(Path(folder).glob("inventory-*.json")), [])

    def test_interactive_eof_aborts_without_saving(self):
        def ask(_prompt):
            raise EOFError

        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    [], credentials_loader=lambda *_args, **_kwargs: self.fail("must not log in"),
                    transport_factory=lambda _credentials: self.fail("must not enumerate"),
                    now=NOW, input_fn=ask)
            self.assertEqual(code, 1)
            self.assertEqual(list(Path(folder).glob("inventory-*.json")), [])

    def test_progress_reports_pages_and_projects(self):
        calls = []
        inventory.collect_inventory(
            FakeTransport(), ["script-bound"], now=NOW,
            progress=lambda *args: calls.append(args))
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
                    now=NOW)
            self.assertEqual(code, 130)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
