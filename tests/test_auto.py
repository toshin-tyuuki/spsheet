import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from spsheet_auto import engine
from spsheet_auto.cli import Inbox, validate
from spsheet_write import cli
from spsheet_write.changes import ChangePlan, ReviewError, approval_groups, parse_plan, selected_plan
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

    def test_delivery_label_is_only_used_for_display(self):
        folder = self.home.resolve()
        cli.deliver(PLAN, folder, project="売上（12月）", require_review=True)
        proposal, required, filename, name = Inbox(folder, set()).receive()
        self.assertEqual(proposal, PLAN)
        with patch.object(cli, "review", return_value=1) as review:
            engine.process(self.store, proposal, self.connect, require_review=required,
                           filename=filename, project=name)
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
        p = plan(op("append", values=[["=literal", 45, True]]))
        self.assertEqual(self.process(p), "自動適用")
        payload = self.http.batch_update.call_args.args[1]["requests"][0]["appendCells"]
        self.assertEqual(payload["rows"][0]["values"][0]["userEnteredValue"], {"stringValue": "=literal"})
        self.assertNotIn("literal", str(self.store.history()))
        self.assertEqual(self.store.decide(plan(op("write", range="B2", values=[[1]]))), "確認")
        with self.assertRaises(ReviewError):
            plan(op("append", values=[[{"formula": "=1"}]]))

    def test_rich_text_requires_review(self):
        self.allow("edit")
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

    def test_delivery_order_and_review_flag(self):
        folder = self.home.resolve()
        first, second = plan(ADD), plan(op("append", values=[[2]]))
        with patch.object(cli.secrets, "token_hex", side_effect=["f"*32, "0"*32]), \
                patch.object(cli.time, "time_ns", side_effect=[100, 101]):
            cli.deliver(first, folder, require_review=True)
            cli.deliver(second, folder)
        queue = Inbox(folder, set())
        self.assertEqual(queue.receive()[:2], (first, True))
        self.assertEqual(queue.receive()[:2], (second, False))

    def test_legacy_order_and_restart(self):
        folder = self.home.resolve()
        for name, stamp in [("f", 100), ("0", 200)]:
            path = folder / (name*32 + ".spsheet")
            plan(op("append", values=[[stamp]])).save(path)
            os.utime(path, (stamp, stamp))
        queue = Inbox(folder, set())
        first, _, name, project = queue.receive()
        self.assertIsNone(project)
        self.assertEqual(first.changes[0]["values"], [[100]])
        self.store.claim(first, name)
        # A fresh instance skips the processed file without parsing it again.
        reopened = engine.Store(self.home / "history.sqlite")
        self.addCleanup(reopened.db.close)
        with patch("spsheet_auto.cli.parse_plan", wraps=parse_plan) as parse:
            restarted = Inbox(folder, reopened.received())
            self.assertEqual(restarted.receive()[0].changes[0]["values"], [[200]])
            parse.assert_called_once()

    def test_restart_skips_thousand_processed_files(self):
        folder = self.home.resolve()
        names = [f"{i:032x}.spsheet" for i in range(1000)]
        for name in names:
            (folder / name).touch()
        with self.store.db:
            self.store.db.executemany("INSERT INTO received VALUES(?)", [(name,) for name in names])
        cli.deliver(PLAN, folder)
        reopened = engine.Store(folder / "history.sqlite")
        self.addCleanup(reopened.db.close)
        queue = Inbox(folder, reopened.received())
        with patch("spsheet_auto.cli.parse_plan", wraps=parse_plan) as parse:
            self.assertEqual(queue.receive()[0], PLAN)
            self.assertFalse(queue.pending)
            parse.assert_called_once()

    def test_old_history_still_blocks_replay(self):
        proposal = plan(ADD)  # Includes an unused tab, counted in the old digest.
        old = engine.fingerprint(proposal, legacy=True)
        with self.store.db:
            self.store.db.execute("INSERT INTO jobs VALUES(?,?,?,?,?)", (old, SID, 0, "自動適用", "作成"))
        self.assertIsNone(self.store.claim(proposal, "old.spsheet"))
        self.assertIsNone(self.store.claim(ChangePlan(SID, "再送", {}, [ADD])))
        self.assertEqual(len(self.store.history()), 1)

    def test_default_delivery(self):
        from spsheet_auto import cli as auto
        key = self.home / "synthetic.json"
        key.write_text("{}")
        inbox = self.home / ".spsheet-inbox"
        draft = self.home / "draft.json"
        proposal = plan(ADD)
        draft.write_text(json.dumps(vars(proposal)))
        with patch.object(auto.protection, "warning", return_value=None), \
                patch.object(Path, "home", return_value=self.home), patch.object(auto, "dashboard"), \
                patch("spsheet_auto.gui.setup_dialog", return_value=[str(inbox), str(key)]), \
                patch.object(cli, "writer") as auth, redirect_stdout(io.StringIO()):
            with self.assertRaises(OSError):
                cli.deliver(proposal, inbox)
            self.assertFalse(inbox.exists())
            self.assertEqual(auto.main(["setup"]), 0)
            queue = Inbox(inbox, set())
            for flag in ("--send", "--send-for-review"):
                cli.main(["plan", "--changes", str(draft), "-o", str(self.home / (flag + ".json")), flag])
                self.assertEqual(queue.receive()[:2], (proposal, flag == "--send-for-review"))
            auth.assert_not_called()

    def test_force_review_even_with_grant(self):
        self.allow("create")
        with patch.object(cli, "review", return_value=1) as review:
            self.assertEqual(engine.process(self.store, PLAN, self.connect, require_review=True), "見送り")
            review.assert_called_once()
        self.http.batch_update.assert_not_called()
        self.assertEqual(self.store.decide(PLAN), "許可")

    def test_offline_delivery(self):
        inbox = self.home / "shared"
        inbox.mkdir()
        draft = self.home / "draft.json"
        proposal = plan(ADD)
        draft.write_text(json.dumps(vars(proposal)))
        with patch.object(cli, "writer") as auth, redirect_stdout(io.StringIO()):
            cli.main(["plan", "--changes", str(draft), "-o", str(self.home / "out.json"), "--inbox", str(inbox)])
            auth.assert_not_called()
        queue = Inbox(inbox, set())
        self.assertEqual(queue.receive()[:2], (proposal, False))
        self.assertIsNone(queue.receive())
        with self.assertRaises(ReviewError):
            validate(inbox, next(inbox.iterdir()), self.home / "private")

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

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_setup_dashboard_and_revoke(self):
        import tkinter as tk
        from tkinter import ttk
        from spsheet_auto import gui, cli as auto

        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")

        def widgets(parent):
            for child in parent.winfo_children():
                yield child
                yield from widgets(child)

        def press(parent, text):
            button = next(w for w in widgets(parent) if isinstance(w, ttk.Button) and w.cget("text") == text)
            self.assertFalse(button.instate(["disabled"]))
            button.invoke()

        def setup(root):
            press(root, "受信フォルダを選ぶ")
            press(root, "専用の鍵を選ぶ")
            press(root, "保存して開始")

        with patch.object(tk.Tk, "mainloop", setup), patch.object(gui.messagebox, "askokcancel", return_value=True), \
                patch.object(gui.filedialog, "askdirectory", return_value="folder"), \
                patch.object(gui.filedialog, "askopenfilename", return_value="synthetic"):
            self.assertEqual(gui.setup_dialog(), ["folder", "synthetic"])

        self.allow("append")
        self.store.update(SID, {"delete": ("禁止", 0)})
        self.store.claim(PLAN)

        callbacks = []

        def manage(root):
            # A replay must leave a final status, not the in-progress message.
            with patch.object(Inbox, "receive", return_value=(PLAN, False, "duplicate.spsheet", None)):
                callbacks.pop()()
            self.assertTrue(any(isinstance(w, ttk.Label) and "再実行しません" in w.cget("text")
                                for w in widgets(root)))
            press(root, "許可を管理")
            press(root, "受信を停止して閉じる")

        def revoke(root, dialog):
            press(dialog, "許可をすべて取り消す")

        with patch.object(tk.Tk, "after", side_effect=lambda ms, callback: callbacks.append(callback)), \
                patch.object(tk.Tk, "mainloop", manage), patch.object(tk.Tk, "wait_window", revoke), \
                patch.object(gui.messagebox, "askyesno", return_value=True):
            auto.dashboard(self.store, self.home, self.connect)
        self.assertEqual(self.store.rules(SID), {"append": ("確認", 0), "delete": ("禁止", 0)})
        self.connect.assert_not_called()
