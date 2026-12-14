import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from spsheet_write import engine
from spsheet_core import access
from spsheet_write import cli
from spsheet_write.changes import ChangePlan, ReviewError, approval_groups, selected_plan
from test_changes import ADD, op, plan, existing
from test_write import PLAN, SID, metadata


class AutoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.store = engine.Store(self.home / "history.sqlite")
        self.addCleanup(self.store.db.close)
        self.http = Mock()
        self.http.fetch_sheet_metadata.return_value = metadata()
        self.connect = Mock(return_value=self.http)

    def allow(self, *actions):
        self.store.update(SID, {a: ("許可", 0) for a in actions})

    def process(self, proposal):
        return engine.process(self.store, proposal, self.connect)

    def test_project_label_is_only_used_for_display(self):
        with patch.object(cli, "review", return_value=1) as review:
            engine.process(self.store, PLAN, self.connect, require_review=True, project="売上（12月）")
        self.assertEqual(review.call_args.kwargs["project"], "売上（12月）")
        self.http.batch_update.assert_not_called()

    def test_default_manual_and_no_grant_on_cancel(self):
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(PLAN), "見送り")
            review.assert_called_once()
        self.assertEqual(self.store.rules(SID), {})
        self.http.batch_update.assert_not_called()

    def test_explicit_denial_takes_priority_and_never_connects(self):
        self.store.update(SID, {"delete": ("禁止", 0)})
        self.assertEqual(self.process(plan(ADD, op("delete"))), "禁止")
        self.connect.assert_not_called()

    def test_expiry_and_scope(self):
        self.store.update(SID, {"create": ("許可", int(time.time())-1)})
        self.assertEqual(self.store.decide(PLAN), "確認")
        self.allow("create")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.assertEqual(self.store.decide(ChangePlan("b"*24, "test", {}, [ADD])), "確認")
        self.store.update(SID, {"create": ("確認", 0)})
        self.assertEqual(self.store.decide(PLAN), "確認")

    def test_create_tracks_only_applied_id_and_name(self):
        self.allow("create", "managed")
        self.assertEqual(self.process(plan(ADD)), "自動適用")
        gid = self.http.batch_update.call_args.args[1]["requests"][0]["addSheet"]["properties"]["sheetId"]
        def update(key):
            return ChangePlan(SID, "test", {"入力": key}, [op("write", "入力", range="A1", values=[[3]])])
        self.assertEqual(self.store.decide(update(gid)), "許可")
        self.assertEqual(self.store.decide(update(gid-1)), "確認")
        self.assertEqual(self.store.decide(plan(op("write", range="A1", values=[[3]]))), "確認")
        self.assertEqual(self.process(plan(ADD)), "受付済み")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "自動適用")

    def test_new_tab_does_not_allow_formula_or_other_tab(self):
        self.allow("create")
        mixed = plan(ADD, op("write", range="B2", values=[[123]]))
        formula = plan(ADD, op("write", "入力", range="A1", values=[[{"formula": "=1"}]]))
        for p in [mixed, formula]:
            self.assertEqual(self.store.decide(p), "確認")

    def test_append_only(self):
        self.allow("append")
        self.store.update(SID, {}, append_ids={0})
        p = plan(op("append", values=[["=literal", 45, True]]))
        self.assertEqual(self.process(p), "自動適用")
        payload = self.http.batch_update.call_args.args[1]["requests"][0]["appendCells"]
        self.assertEqual(payload["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "=literal"})
        self.assertNotIn("literal", str(self.store.history()))
        self.assertEqual(self.store.decide(plan(op("write", range="B2", values=[[1]]))), "確認")
        with self.assertRaises(ReviewError):
            plan(op("append", values=[[{"formula": "=1"}]]))

    def test_managed_tab_grant_does_not_authorize_overwriting_data(self):
        with self.store.db:
            self.store.db.execute("INSERT INTO managed VALUES(?,?,?)", (SID, 0, "明細"))
        self.allow("managed")
        self.http.fetch_sheet_metadata.side_effect = [metadata(), existing(3)]
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(self.process(plan(op("write", range="B2:C2", values=[[4, 5]]))), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_rich_text_requires_review(self):
        self.store.update(SID, {"edit": ("確認", 0)})
        data = existing(3)
        data["sheets"][0]["data"][0]["rowData"][0]["values"][0]["textFormatRuns"] = [{"startIndex": 0}]
        self.http.fetch_sheet_metadata.side_effect = [metadata(), data]
        with patch.object(cli, "review", return_value=1) as review:
            self.process(plan(op("write", range="B2:C2", values=[[4, 5]])))
            review.assert_called_once()
        self.http.batch_update.assert_not_called()

    def test_revocation_during_check(self):
        self.allow("create")
        def revoke(*args, **kwargs):
            self.store.update(SID, {"create": ("禁止", 0)})
            return metadata()
        self.http.fetch_sheet_metadata.side_effect = revoke
        self.assertTrue(self.process(PLAN).startswith("適用前に停止"))
        self.http.batch_update.assert_not_called()

    def test_unknown_result_blocks_replay(self):
        self.allow("create")
        self.http.batch_update.side_effect = TimeoutError()
        self.assertEqual(self.process(PLAN), "結果未確認")
        self.assertEqual(self.process(PLAN), "受付済み")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "結果未確認")

    def test_history_failure_after_remote_apply_is_reported_as_unknown(self):
        import sqlite3

        self.allow("create")
        with patch.object(self.store, "sent", side_effect=sqlite3.OperationalError("disk full")):
            self.assertEqual(self.process(PLAN), "結果未確認")
        self.http.batch_update.assert_called_once()
        self.assertEqual(self.process(PLAN), "受付済み")
        self.http.batch_update.assert_called_once()

    def test_global_pause_turns_grants_into_confirmation(self):
        self.allow("create")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.store.set_paused(True)
        self.assertEqual(self.store.decide(PLAN), "確認")
        self.store.update(SID, {"delete": ("禁止", 0)})
        self.assertEqual(self.store.decide(plan(ADD, op("delete"))), "禁止")

    def test_no_op_change_is_reported_without_opening_confirmation(self):
        proposal = plan(op("append", values=[[1]]))
        self.store.update(SID, {"append": ("確認", 0)})
        empty = type("EmptyBatch", (), {"requests": []})()
        with patch.object(cli, "target", return_value=("file", {}, {}, empty)), \
                patch.object(cli, "review") as review:
            self.assertEqual(self.process(proposal), "変更なし")
        review.assert_not_called()
        self.assertEqual(self.store.history()[0][2], "変更なし")

    def test_selected_append_is_reserved_before_network_call(self):
        self.allow("append")
        append = op("append", values=[[1]])
        mixed = plan(append, ADD)
        chosen = selected_plan(mixed, approval_groups(mixed), [True, False])

        def review(proposal, http, session, project=None):
            reviewed = cli.target(http, chosen)
            gid = cli.apply_once(http, chosen, reviewed, before_send=session.before_send)
            session.applied(gid)
            return 0

        with patch.object(cli, "review", review):
            self.assertEqual(self.process(mixed), "確認して適用")
        self.assertEqual(self.process(mixed), "受付済み")
        self.assertEqual(self.process(plan(append)), "受付済み")
        extra = ChangePlan(SID, "別の目的", {"明細": 0, "別": 1}, [dict(append, group="A")])
        self.assertEqual(self.process(extra), "受付済み")
        self.http.batch_update.assert_called_once()
        self.assertEqual(len(self.store.history()), 1)

    def test_partial_unknown_result_and_second_selection(self):
        selected = plan(op("append", values=[[2]]))
        first = self.store.claim(plan(*selected.changes, ADD))
        self.store.start_send(first, selected)
        other = engine.Store(self.home / "history.sqlite")
        self.addCleanup(other.db.close)
        second = other.claim(plan(*selected.changes, dict(ADD, rows=5)))
        with self.assertRaisesRegex(ReviewError, "受付済み"):
            other.start_send(second, selected)
        self.assertIsNone(self.store.claim(selected))

    def test_send_runs_the_write_engine_without_a_broker(self):
        draft = self.home / "draft.json"
        proposal = plan(ADD)
        draft.write_text(json.dumps(vars(proposal)))
        def run(callback, *, store_class, report):
            self.assertIs(report, print)
            self.assertIs(store_class, engine.Store)
            with patch.object(cli, "review", return_value=1):
                return callback(self.store)

        with patch.object(access, "run", side_effect=run) as run_access, \
                patch.object(cli, "writer", self.connect), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["plan", "--changes", str(draft), "-o", str(self.home / "a.json"),
                                       "--send-for-review"]), 1)
        run_access.assert_called_once()

    def test_human_apply_uses_the_same_permission_and_history_path(self):
        draft = self.home / "pivot.json"
        PLAN.save(draft)

        def run(callback, *, store_class, report):
            self.assertIs(report, print)
            self.assertIs(store_class, engine.Store)
            with patch.object(cli, "writer", self.connect), patch.object(cli, "review", return_value=1):
                return callback(self.store)

        with patch.object(access, "run", side_effect=run) as run_access, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["apply", str(draft)]), 1)
        run_access.assert_called_once()
        self.assertEqual(self.store.history()[0][2], "見送り")
        self.http.batch_update.assert_not_called()

    def test_removed_wait_option_fails_before_any_online_execution(self):
        draft, saved = self.home / "draft.json", self.home / "saved.json"
        draft.write_text(json.dumps(vars(plan(ADD))))
        with patch.object(access, "run") as run, redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["plan", "--changes", str(draft), "-o", str(saved), "--send", "--wait", "1"])
        run.assert_not_called()
        self.assertFalse(saved.exists())

    def test_old_history_still_blocks_replay(self):
        proposal = plan(ADD)  # Includes an unused tab, counted in the old digest.
        old = engine.fingerprint(proposal, legacy=True)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (old, SID, 0, "自動適用", "作成"))
        self.assertIsNone(self.store.claim(proposal))
        self.assertIsNone(self.store.claim(ChangePlan(SID, "再送", {}, [ADD])))
        self.assertEqual(len(self.store.history()), 1)

    def test_force_review_even_with_grant(self):
        self.allow("create")
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, require_review=True), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()
        self.assertEqual(self.store.decide(PLAN), "許可")

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_first_approval_and_persistent_rule(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            outer = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        outer.withdraw()
        self.addCleanup(outer.destroy)
        original = tk.Tk.wait_window

        def visit(parent):
            for child in parent.winfo_children():
                yield child
                yield from visit(child)

        def choose(root, window):
            buttons = list(visit(root))
            next(b for b in buttons if isinstance(b, ttk.Radiobutton) and b.cget("value") == "always").invoke()
            next(b for b in buttons if isinstance(b, ttk.Button) and b.cget("text") == "確認してタブを追加").invoke()
            def close():
                button = next(b for b in buttons if isinstance(b, ttk.Button) and b.winfo_exists() and b.cget("text") == "閉じる")
                if button.instate(["disabled"]):
                    root.after(20, close)
                else:
                    root.after_cancel(timeout)
                    button.invoke()
            root.after(30, close)
            timeout = root.after(3000, root.destroy)
            original(root, window)

        with patch.object(tk.Tk, "wait_window", choose):
            self.assertEqual(self.process(PLAN), "確認して適用")
        self.assertEqual(self.store.decide(PLAN), "許可")
        self.assertEqual(self.process(plan(ADD)), "自動適用")
        self.assertEqual(self.http.batch_update.call_count, 2)
