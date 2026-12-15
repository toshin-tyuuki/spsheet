"""Only synthetic proposals and isolated, authenticated loopback peers."""
from contextlib import chdir, redirect_stdout, redirect_stderr
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import tempfile
import subprocess
import sys
import unittest
from unittest.mock import patch

from spsheet_auto import server
from spsheet_core import access, outcome, projects, receiver
from spsheet_get import cli, execution
from spsheet_write import cli as writer
from test_changes import ADD, plan
from test_write import SID


class TypedResults(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.enterContext(patch.object(access, "home", return_value=self.root))
        self.enterContext(patch.object(access.protection, "warning", return_value=None))
        self.enterContext(patch.object(receiver, "enabled", return_value=False))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        projects.project("demo", create=True)
        self.args = ["request", "structure", SID, "--project", "demo", "--result-format=json"]

    def result(self, status):
        self.assertEqual(len(self.output.getvalue().splitlines()), 1)
        data = json.loads(self.output.getvalue())
        self.assertEqual(data["status"], status)
        self.assertIn(data["request_ref"], self.errors.getvalue())
        for private in (SID, "private-canary", str(self.root)):
            self.assertNotIn(private, self.output.getvalue() + self.errors.getvalue())
        return data

    def test_help_without_tk_or_receiver(self):
        script = """
import sys
sys.modules["tkinter"] = None
from spsheet_get import cli
from spsheet_write import cli as write
for args in (["review-cells"], ["structure"], ["request", "cells"], ["request", "gas"]):
    assert cli.read_main(args + ["--help"]) == 0
try:
    write.main(["plan", "--help"])
except SystemExit as exc:
    assert exc.code == 0
else:
    raise AssertionError
"""
        subprocess.run([sys.executable, "-c", script], check=True, stdout=subprocess.PIPE)
        self.assertEqual(cli.read_main(["request", "structure", "--help"]), 0)
        for flag in ("--output", "--header", "--follow-id", "--include-setting-values"):
            self.assertNotIn(flag, self.output.getvalue())

    def test_policy_change_after_publication_blocks_future_grant(self):
        def save(*args, **kwargs):
            kwargs["before_publish"]()
            store.update(SID, {"structure": ("禁止", 0)})
            return {"ok": True, "status": "saved"}
        store = access.Store(self.root / "history.sqlite")
        self.addCleanup(store.db.close)
        decision = dict(disclosure="limited", grant=("許可", 0))
        with patch.object(execution, "_choose_structure_disclosure", return_value=decision), \
                patch.object(execution, "fetch_structure", side_effect=save):
            self.assertEqual(cli.main(self.args), 0)
        result = self.result("artifact_released")
        self.assertEqual(result["grant_result"], "conflict")
        self.assertEqual(store.mode(SID, "structure"), "禁止")
        self.assertEqual(store.db.execute("SELECT state FROM attempts WHERE request_ref=?",
                                          (result["request_ref"],)).fetchone(), ("PUBLISHED",))

    def test_history_failure_never_saves_future_grant(self):
        import sqlite3
        decision = dict(disclosure="limited", grant=("許可", 0))
        with patch.object(execution, "_choose_structure_disclosure", return_value=decision), \
                patch.object(execution, "fetch_structure", return_value={"ok": True, "status": "saved"}), \
                patch.object(access.Store, "log", side_effect=sqlite3.OperationalError), \
                patch.object(access.Store, "compare_update") as update:
            self.assertEqual(cli.main(self.args), 3)
            update.assert_not_called()
        self.assertEqual(self.result("published_unrecorded")["grant_result"], "failed")

    def test_private_exception_after_visibility_is_unknown(self):
        def fail(*args, **kwargs):
            kwargs["before_publish"]()
            raise OSError("private-canary")
        store = access.Store(self.root / "history.sqlite")
        self.addCleanup(store.db.close)
        store.update(SID, {"structure": ("許可", 0)})
        with patch.object(execution, "fetch_structure", side_effect=fail):
            self.assertEqual(cli.main(self.args), 3)
        self.result("publication_unknown")
        self.assertEqual(store.db.execute("SELECT state FROM attempts").fetchone(), ("VISIBLE_UNCONFIRMED",))

    def test_command_and_handle_are_bound_to_effect(self):
        ref = "R-" + "0" * 32
        for status, command in [("applied", "read"), ("artifact_released", "write"), ("verified", "")]:
            with self.assertRaises(ValueError):
                outcome.Outcome(status).project(command, ref)
        for handle in ("../private", "rel-" + "a" * 31, "rel-" + "A" * 32):
            with self.assertRaises(ValueError):
                outcome.Outcome("verified", release_handle=handle)
        handle = "rel-" + "a" * 32
        self.assertEqual(outcome.Outcome("verified", release_handle=handle).project("read", ref)["release_handle"], handle)

    def test_offline(self):
        plan(ADD).save(Path("proposal.json"))
        self.assertEqual(writer.main(["plan", "--changes", "proposal.json", "-o", "out.json",
                                      "--result-format=json"]), 0)
        self.result("proposal_saved")

    def test_failure_after_json_is_visible(self):
        store = access.Store(self.root / "history.sqlite")
        store.update(SID, {"structure": ("許可", 0)})
        store.db.close()
        with patch.object(execution.google, "reader", return_value=object()), \
                patch.object(execution.structure, "extract", return_value=("{}", 0)), \
                patch.object(execution.cell_exports, "save_index", side_effect=OSError("private-canary")):
            self.assertEqual(cli.main(self.args), 3)
        self.assertEqual(len(list(Path("projects/demo/data").glob("*.json"))), 1)
        self.result("published_unrecorded")

    def test_negotiated_loopback(self):
        def run(kind, args, report):
            report("private-canary")
            return outcome.finish(outcome.Outcome("artifact_released"))
        with patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(execution, "execute", side_effect=lambda store, *a, **kw: run(*a, **kw)), \
                server.listen() as (listener, key), \
                ThreadPoolExecutor() as pool:
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
            self.assertEqual(cli.main(self.args), 0)
            task.result()
        self.result("artifact_released")

    def test_old_peer_receives_no_business_payload(self):
        with patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(server, "dispatch", return_value=(1, "old")) as dispatch, \
                server.listen() as (listener, key), ThreadPoolExecutor() as pool:
            task = pool.submit(server.serve_one, listener, key)
            self.assertEqual(cli.main(self.args), 1)
            task.result()
            dispatch.assert_called_once_with({"capabilities": True})
        self.result("unsupported")

    def test_wrong_ref_unknown_status_and_lost_reply_never_resend(self):
        for bad in ("mismatch", "unrecognized", "disconnect"):
            with self.subTest(bad=bad):
                self.output.seek(0)
                self.output.truncate()
                def exchange(sock, stream, key, nonce, raw, timeout):
                    if json.loads(raw) == {"capabilities": True}:
                        return 0, outcome.SCHEMA
                    if bad == "disconnect":
                        raise ConnectionError
                    data = outcome.Outcome("artifact_released").project("read", json.loads(raw)["request_ref"])
                    data["request_ref" if bad == "mismatch" else "status"] = bad
                    return 0, json.dumps(data)
                with patch.object(receiver, "enabled", return_value=True), \
                        patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                        patch.object(receiver, "_session", return_value=(1, b"")), \
                        patch.object(receiver.socket, "create_connection"), patch.object(receiver, "_authenticate"), \
                        patch.object(receiver, "_exchange", side_effect=exchange) as call:
                    self.assertEqual(cli.main(self.args), 3)
                    self.assertEqual(call.call_count, 2)
                self.result("unknown")
