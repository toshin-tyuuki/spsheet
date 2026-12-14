import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_get import compact
from spsheet_write import cli
from spsheet_write.plan import Plan
from spsheet_write.changes import ChangePlan

SID = "abcdefghijklmnopqrstuv"
PLAN = Plan(SID, 0, "明細", "B3:G", "部門別", "予算の確認",
            ("B", "D"), (("SUM", "G", "金額"), ("COUNTA", "C", "件数")))


def metadata():
    return {"properties": {"title": "合成データ"}, "sheets": [{"properties": {
        "sheetId": 0, "sheetType": "GRID", "title": "明細",
        "gridProperties": {"rowCount": 100, "columnCount": 7},
    }}]}


class WriteTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "proposal.json"
        self.http = Mock()
        self.http.fetch_sheet_metadata.side_effect = lambda *a, **k: metadata()

    def test_read_exports_tab_id(self):
        meta = metadata()
        meta["sheets"][0]["properties"]["sheetId"] = 137
        doc = compact.to_v2({"spreadsheets": [meta]})
        self.assertEqual(doc["spreadsheets"][0]["sheets"][0]["sheet_id"], 137)

    @patch("spsheet_write.cli.writer")
    def test_plan_and_preview_are_offline(self, writer):
        with redirect_stdout(io.StringIO()):
            cli.main(["plan", "--id", SID, "--source-id", "0", "--source", "明細",
                      "--range", "B3:G", "--title", "部門別", "--purpose", "予算の確認",
                      "--group", "B", "--group", "D", "--metric", "SUM", "G", "金額",
                      "--metric", "COUNTA", "C", "件数", "-o", str(self.file)])
        with patch.object(cli, "review") as review:
            cli.main(["review", str(self.file)])
            review.assert_called_once_with(PLAN, None, project=None)
        writer.assert_not_called()
        with self.assertRaises(FileExistsError):
            PLAN.save(self.file)

    def test_untrusted_proposal(self):
        for change in (dict(groups=("A",)), dict(area="A5:B5"), dict(area="A1:ZZZ0"),
                       dict(title="明細"), dict(source_id=True), dict(purpose="x\ny"),
                       dict(metrics=(("FORMULA", "D", "集計"),)), dict(groups=("B", "B"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(PLAN, **change)
        PLAN.save(self.file)
        data = json.loads(self.file.read_bytes())
        data["requests"] = []
        self.file.write_text(json.dumps(data))
        with patch.object(cli, "writer") as writer, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["apply", str(self.file)])
        writer.assert_not_called()

    def test_only_new_tab_receives_pivot(self):
        reviewed = cli.target(self.http, PLAN)
        gid = cli.apply_once(self.http, PLAN, reviewed)
        self.http.batch_update.assert_called_once()
        sid, batch = self.http.batch_update.call_args.args
        self.assertEqual(sid, SID)
        add, update = batch["requests"]
        self.assertEqual(add, {"addSheet": {"properties": {"sheetId": gid, "title": PLAN.title}}})
        cells = update["updateCells"]
        self.assertEqual(cells["start"]["sheetId"], gid)
        self.assertEqual(cells["fields"], "pivotTable")
        pivot = cells["rows"][0]["values"][0]["pivotTable"]
        self.assertEqual(pivot["source"], dict(sheetId=0, startRowIndex=2,
                                               startColumnIndex=1, endColumnIndex=7))
        self.assertEqual([r["sourceColumnOffset"] for r in pivot["rows"]], [0, 2])
        self.assertEqual([v["sourceColumnOffset"] for v in pivot["values"]], [5, 1])
        self.assertEqual(self.http.fetch_sheet_metadata.call_count, 2)
        self.assertNotIn("rowData", cli.FIELDS)

    def test_timeout_does_not_retry_or_reload_plan(self):
        PLAN.save(self.file)
        reviewed_plan = cli.load_plan(self.file)
        self.file.write_text("{}", encoding="utf-8")
        self.http.batch_update.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            cli.apply_once(self.http, reviewed_plan, cli.target(self.http, reviewed_plan))
        self.http.batch_update.assert_called_once()

    def test_bounded_source(self):
        plan = replace(PLAN, area="B3:G100")
        source = plan.batch(1)["requests"][1]["updateCells"]["rows"][0]["values"][0]["pivotTable"]["source"]
        self.assertEqual(source["endRowIndex"], 100)
        with self.assertRaises(cli.ReviewError):
            cli.target(self.http, replace(PLAN, area="B3:G101"))

    def test_conflicts(self):
        reviewed = cli.target(self.http, PLAN)
        for change in (dict(title="別名"), dict(sheetId=3), dict(title=PLAN.title),
                       dict(gridProperties=dict(rowCount=99, columnCount=7))):
            meta = metadata()
            meta["sheets"][0]["properties"].update(change)
            self.http.fetch_sheet_metadata.side_effect = None
            self.http.fetch_sheet_metadata.return_value = meta
            with self.assertRaises(cli.ReviewError):
                cli.apply_once(self.http, PLAN, reviewed)
        self.http.batch_update.assert_not_called()

    @patch("spsheet_write.cli.choose_plan", return_value="")
    @patch("spsheet_write.cli.writer")
    def test_picker_cancel_never_connects(self, writer, picker):
        self.assertEqual(cli.main(["apply"]), 1)
        writer.assert_not_called()

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_mock_gui_cancel_and_apply(self):
        import tkinter as tk
        from tkinter import ttk

        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        original = tk.Tk.mainloop

        def click(root):
            def visit(parent, name):
                for child in parent.winfo_children():
                    if isinstance(child, ttk.Button) and child.cget("text") == name and not child.instate(["disabled"]):
                        if name == "閉じる" and timeout is not None:
                            root.after_cancel(timeout)
                        child.invoke()
                        return True
                    if visit(child, name):
                        return True
                return False
            timeout = None
            self.assertTrue(visit(root, button))
            if button != "閉じる":
                def close_when_ready():
                    if not visit(root, "閉じる"):
                        root.after(20, close_when_ready)

                root.after(20, close_when_ready)
                timeout = root.after(5000, root.destroy)
                original(root)

        with patch.object(tk.Tk, "mainloop", click):
            button = "閉じる"
            self.assertEqual(cli.review(PLAN, self.http), 1)
            self.http.batch_update.assert_not_called()
            button = "確認してタブを追加"
            self.assertEqual(cli.review(PLAN, self.http), 0)
            self.http.batch_update.assert_called_once()

            self.http.batch_update.reset_mock()
            button = "確認して適用"
            proposal = ChangePlan(SID, "列の整理", {"明細": 0}, [
                {"op": "remove", "sheet": "明細", "axis": "COLUMNS", "start": 2, "count": 1},
            ])
            self.http.fetch_sheet_metadata.side_effect = lambda *a, **kw: (
                {"sheets": [{"properties": {"title": "明細", "sheetId": 0}, "data": [{"startColumn": 1}]}]}
                if "ranges" in kw["params"] else metadata())
            with patch("tkinter.messagebox.askyesno", return_value=False) as confirm, patch.object(
                    cli, "choose_changes", return_value=[True]) as choose:
                self.assertEqual(cli.review(proposal, self.http), 1)
                self.http.batch_update.assert_not_called()
                choose.assert_called_once_with(proposal, [[0]], [False], session=None, project=None)
                self.assertIn("2～2 列目", confirm.call_args.args[1])
                confirm.return_value = True
                self.assertEqual(cli.review(proposal, self.http), 0)
                self.http.batch_update.assert_called_once()

    def test_shared_key_clients(self):
        from spsheet_core import google
        with patch("gspread.service_account") as auth:
            http = cli.writer()
            self.assertEqual(auth.call_args.kwargs, {"scopes": [google.EDIT]})
            http.set_timeout.assert_called_once_with(google.TIMEOUT)
            google.reader()
            self.assertEqual(auth.call_args.kwargs, {"scopes": [google.READONLY], "http_client": google.RetryingReader})

    def test_reader_retries_only_transient_errors(self):
        from gspread.exceptions import APIError
        from spsheet_core import google

        def error(code):
            response = Mock(status_code=code)
            response.json.return_value = {"error": {"code": code, "message": "synthetic", "status": "X"}}
            return APIError(response)

        reader = google.RetryingReader.__new__(google.RetryingReader)
        reader.sleep = Mock()
        with patch.object(google.HTTPClient, "request", side_effect=[error(429), error(500), "ok"]) as send:
            self.assertEqual(reader.request("get", "u"), "ok")
            self.assertEqual(send.call_count, 3)
        waits = [call.args[0] for call in reader.sleep.call_args_list]
        self.assertTrue(2 <= waits[0] < 3 and 4 <= waits[1] < 5)
        for code in (503, 403):
            with self.subTest(code=code), patch.object(google.HTTPClient, "request", side_effect=error(code)) as send:
                with self.assertRaises(APIError):
                    reader.request("get", "u")
                send.assert_called_once()
        reader.sleep.reset_mock()
        with patch.object(google.HTTPClient, "request", side_effect=error(429)) as send, self.assertRaises(APIError):
            reader.request("get", "u")
        self.assertEqual(send.call_count, google.RETRIES + 1)
        self.assertLessEqual(max(call.args[0] for call in reader.sleep.call_args_list), google.MAX_WAIT)

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_selection_screen(self):
        import tkinter as tk
        from tkinter import ttk

        proposal = ChangePlan(SID, "タブを入れ替える", {"明細": 0}, [
            {"op": "add", "sheet": "新規", "rows": 100, "cols": 5},
            {"op": "delete", "sheet": "明細"},
        ])

        def visit(widget):
            yield widget
            for child in widget.winfo_children():
                yield from visit(child)

        def click(root):
            root.update_idletasks()
            widgets = list(visit(root))
            labels = [w.cget("text") for w in widgets if isinstance(w, ttk.Label)]
            self.assertIn(f"案件　売上・返品\n対象ID　{SID}", labels)
            boxes = [w for w in widgets if isinstance(w, ttk.Checkbutton)]
            self.assertEqual([b.instate(["selected"]) for b in boxes], [True, False])
            # Bulk actions: select all, safe only, clear all
            next(w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == "すべて選択").invoke()
            self.assertEqual([b.instate(["selected"]) for b in boxes], [True, True])
            next(w for w in widgets if isinstance(w, ttk.Button) and w.cget("text") == "安全な変更のみ選択").invoke()
            self.assertEqual([b.instate(["selected"]) for b in boxes], [True, False])
            proceed = next(w for w in widgets if isinstance(w, ttk.Button)
                           and w.cget("text").startswith("選択内容"))
            boxes[0].invoke()
            self.assertTrue(proceed.instate(["disabled"]))
            boxes[1].invoke()
            self.assertFalse(proceed.instate(["disabled"]))
            proceed.invoke()

        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        with patch.object(tk.Tk, "mainloop", click):
            self.assertEqual(cli.choose_changes(proposal, [[0], [1]], [True, False], project="売上・返品"), [False, True])
