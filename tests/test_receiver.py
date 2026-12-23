"""Loopback in an isolated workspace. Both Google clients are synthetic."""

import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import as_person  # noqa: F401
from offline import text_request
from spsheet_auto import cli as auto
from spsheet_auto import server
from spsheet_core import access, google, outcome, projects, receiver
from spsheet_get import cli as read
from spsheet_write import cli as write
from test_changes import ADD, plan
from test_write import SID


class RangeValidationTest(unittest.TestCase):
    def test_cell_positions_keep_first_proposal_and_separate_tabs(self):
        from types import SimpleNamespace

        from spsheet_core.receiver import _validate_cell_positions

        proposals = (
            SimpleNamespace(sheet="TabA", sheet_id=None, first_row=1, first_col=1, last_row=2, last_col=2),
            SimpleNamespace(sheet="TabA", sheet_id=None, first_row=1, first_col=2, last_row=2, last_col=3),
            SimpleNamespace(sheet="TabB", sheet_id=None, first_row=1, first_col=1, last_row=2, last_col=2),
        )
        _validate_cell_positions(proposals, [[1, "B1"], [2, "C2"], [3, "B1"]])
        for invalid in ([[2, "B1"]], [[1, "C2"]], [[4, "A1"]], [[0, "A1"]], [[1, "private"]]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                _validate_cell_positions(proposals, invalid)
        by_id = (
            SimpleNamespace(sheet="", sheet_id=7, first_row=1, first_col=1, last_row=1, last_col=1),
            SimpleNamespace(sheet="7", sheet_id=None, first_row=1, first_col=1, last_row=1, last_col=1),
        )
        _validate_cell_positions(by_id, [[1, "A1"], [2, "A1"]])


class TransportFramingTest(unittest.TestCase):
    def test_receive_limit_includes_newline_and_requires_terminator(self):
        with patch.object(receiver, "LIMIT", 8):
            self.assertEqual(receiver.receive(io.BytesIO(b"1234567\n")), b"1234567")
            for data in (b"12345678\n", b"12345678", b"1234567"):
                with self.subTest(data=data), self.assertRaises(ValueError):
                    receiver.receive(io.BytesIO(data))

    def test_encode_rejects_non_finite_numbers(self):
        for value in (float("nan"), float("inf"), float("-inf"), {"nested": [float("nan")]}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                receiver.encode(value)


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, {"SPSHEET_RECEIVER": "1"}))
        self.enterContext(patch.object(access.protection, "warning", return_value=None))
        self.auth = self.enterContext(patch("gspread.service_account", side_effect=AssertionError))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        projects.project("demo", create=True)
        self.args = ["request", "structure", SID, "--project", "demo"]

    def test_no_fallback(self):
        self.assertEqual(server.start(), 1)
        self.assertEqual(auto.main(["manage"]), 1)
        for value in ("1", "", "bad"):
            os.environ["SPSHEET_RECEIVER"] = value
            self.assertEqual(read.main(self.args), 1)
            self.assertEqual(write.send(plan(ADD)), 1)
            self.assertEqual(read.main(["structure", SID]), 1)
            for connect in (google.reader, google.writer):
                with self.assertRaises(RuntimeError):
                    connect()
        # Non-boolean text flag is rejected, and non-json --result-format does not enable JSON mode.
        with self.assertRaises(ValueError):
            server.dispatch(
                {
                    "schema": outcome.SCHEMA,
                    "request_ref": "R-" + "0" * 32,
                    "text": 1,
                    "payload": {"read": "structure", "args": {}},
                }
            )
        self.assertFalse(outcome.json_requested(["--result-format", "text"]))
        self.assertTrue(outcome.json_requested(["--result-format", "json"]))
        self.assertTrue(outcome.json_requested(["--result-format=json"]))
        # Oversized payloads report not_sent before opening any connection.
        oversized = {"x": "a" * (receiver.LIMIT + 10)}
        with patch.object(receiver, "_session", side_effect=AssertionError("must not connect")):
            self.assertEqual(receiver.submit(oversized), 1)
        self.auth.assert_not_called()

    def test_sender_protection_and_manual_apply(self):
        proposal = plan(ADD)
        proposal.save(Path("manual.json"))
        with patch.object(receiver, "submit", return_value=0) as submit:
            self.assertEqual(write.main(["apply", "manual.json"]), 0)
            submit.assert_called_once_with({"write": asdict(proposal), "review": True, "project": None, "file": None})
        with (
            patch.object(access.protection, "warning", return_value="blocked"),
            patch.object(receiver.socket, "create_connection") as connect,
        ):
            self.assertEqual(write.send(proposal), 1)
            connect.assert_not_called()
        self.auth.assert_not_called()

    def test_optional_write_key(self):
        del os.environ["SPSHEET_RECEIVER"]
        for invalid in ("", "relative.json"):
            os.environ["SPSHEET_WRITE_KEY"] = invalid
            with self.assertRaises(ValueError):
                google.writer()
        self.auth.assert_not_called()
        self.auth.side_effect = None
        path = str(self.root / "synthetic.json")
        os.environ["SPSHEET_WRITE_KEY"] = path
        google.writer()
        self.auth.assert_called_once_with(filename=path, scopes=[google.EDIT])
        google.reader()
        self.assertNotIn("filename", self.auth.call_args.kwargs)

    def test_revalidate(self):
        for request in (
            {"read": "structure", "args": self.args[2:] + ["--output", "x.json"]},
            {"write": {}, "review": False, "project": None, "file": None},
            {"write": asdict(plan(ADD)), "review": 0, "project": None, "file": None},
            {"write": asdict(plan(ADD)), "review": False, "project": "../bad", "file": None},
            {"write": asdict(plan(ADD)), "review": False, "project": "demo", "file": "../x.json"},
            {"write": asdict(plan(ADD)), "review": False, "project": None, "file": "x.json"},
        ):
            with self.assertRaises(ValueError):
                server.dispatch(request)
        self.auth.assert_not_called()

    def test_retry_is_never_forwarded(self):
        # The session key is readable by the sender, so a forwarded retry cannot prove a human asked.
        proposal = plan(ADD)
        for payload in (
            {"write": asdict(proposal), "review": True, "project": None, "file": None, "retry": True},
            text_request({"write": asdict(proposal), "review": True, "project": None, "file": None, "retry": True}),
        ):
            with patch.object(server.cli, "execute_local") as execute, self.assertRaises(ValueError):
                server.dispatch(payload)
            execute.assert_not_called()
        proposal.save(Path("declined.json"))
        with patch.object(receiver, "submit") as submit, patch.object(write, "execute_local") as execute:
            self.assertEqual(write.main(["retry", "declined.json"]), 1)
        submit.assert_not_called()
        execute.assert_not_called()
        self.assertIn("受信側の端末", self.err.getvalue())

    def test_other_versions_are_refused_before_execution(self):
        ref = "R-" + "0" * 32
        payload = {"write": asdict(plan(ADD)), "review": True, "project": "demo", "file": None}
        old = [
            {"schema": schema, "request_ref": ref, "payload": payload}
            for schema in ("spsheet.result/3", "spsheet.result/1")
        ]
        old += [payload, {"read": "structure", "args": [SID, "--project", "demo"]}]  # display-format senders
        with patch.object(write, "execute_local") as execute, patch.object(server.execution, "execute") as read:
            for request in old:
                with self.subTest(request=request), self.assertRaises(ValueError):
                    server.dispatch(request)
            execute.assert_not_called()
            read.assert_not_called()
        duplicate = outcome.Outcome("duplicate", reason="retry_available", stage="admission", proposed_count=1)
        with patch.object(write, "execute_local", side_effect=lambda *a, **kw: duplicate):
            code, wire = server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": payload})
        self.assertEqual(code, 1)
        self.assertEqual(
            {k: v for k, v in json.loads(wire).items() if k in ("reason", "history", "safe_next")},
            {"reason": "retry_available", "history": "not_asserted", "safe_next": "ask_human_review"},
        )

    def test_disconnect_after_submission_is_unknown(self):
        from concurrent.futures import ThreadPoolExecutor

        def fail_after_probe(request):
            if "capabilities" in request:
                return 0, outcome.SCHEMA
            raise RuntimeError

        with server.listen() as (listener, key), patch.object(server, "dispatch", side_effect=fail_after_probe):
            with ThreadPoolExecutor() as pool:
                job = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
                self.assertEqual(write.send(plan(ADD)), 3)
                with self.assertRaises(RuntimeError):
                    job.result()
        self.auth.assert_not_called()

    def test_session_is_exclusive_and_removed(self):
        with server.listen():
            with self.assertRaises(access.Busy), server.listen():
                self.fail()
            self.assertTrue(receiver.SESSION.exists())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(receiver.SESSION.stat().st_mode), 0o600)
        self.assertFalse(receiver.SESSION.exists())

    def test_session_failure_cleans_up_the_temporary_file(self):
        for failure in ("bind", "write", "replace"):
            with self.subTest(failure=failure):
                receiver.FOLDER.mkdir(exist_ok=True)
                receiver.SESSION.write_text("left by a crash", encoding="utf-8")
                if failure == "bind":
                    context = patch.object(server.receiver, "HOST", "256.0.0.1")
                elif failure == "write":
                    context = patch.object(server.receiver, "encode", side_effect=OSError("synthetic"))
                else:
                    context = patch.object(Path, "replace", side_effect=OSError("synthetic"))
                with context, self.assertRaises(OSError):
                    with server.listen():
                        self.fail("a failed session must not be published")
                self.assertFalse(receiver.SESSION.exists())
                leftovers = [path.name for path in receiver.FOLDER.iterdir() if path.name != "execution.lock"]
                self.assertEqual(leftovers, [])

    def test_dispatch_projects_the_directly_returned_applied_result(self):
        ref = "R-" + "a" * 32
        payload = {"write": asdict(plan(ADD)), "review": True, "project": "demo", "file": None}

        with (
            patch.object(server.cli, "execute_local", return_value=outcome.Outcome("applied", "合成")) as execute,
            patch.object(access, "record_error") as error,
        ):
            code, wire = server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": payload})
        execute.assert_called_once()
        data = json.loads(wire)
        self.assertEqual((code, data["status"], data["effect"], data["safe_next"]), (0, "applied", "applied", "none"))
        error.assert_not_called()

    def test_dispatch_unsettled_failure_is_unknown_not_applied(self):
        ref = "R-" + "f" * 32
        payload = {"write": asdict(plan(ADD)), "review": True, "project": "demo", "file": None}

        def fail_before_settling(*_args, **_kwargs):
            outcome.Outcome("applied", "合成")
            raise RuntimeError("private-canary")

        with (
            patch.object(server.cli, "execute_local", side_effect=fail_before_settling) as execute,
            patch.object(access, "record_error") as error,
        ):
            code, wire = server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": payload})
        execute.assert_called_once()
        data = json.loads(wire)
        self.assertEqual((code, data["status"], data["effect"]), (3, "unknown", "unknown"))
        self.assertNotIn("private-canary", wire)
        error.assert_called_once()
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")

    def test_dispatch_propagates_stop_before_confirmed_result(self):
        ref = "R-" + "c" * 32
        payload = {"write": asdict(plan(ADD)), "review": True, "project": "demo", "file": None}
        for failure in (SystemExit(2), KeyboardInterrupt()):
            with (
                self.subTest(failure=type(failure).__name__),
                patch.object(server.cli, "execute_local", side_effect=failure),
                patch.object(access, "record_error") as error,
            ):
                with self.assertRaises(type(failure)):
                    server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": payload})
                error.assert_not_called()

    def test_dispatch_ignores_and_records_malformed_feedback_without_losing_result(self):
        ref = "R-" + "b" * 32
        payload = {"write": asdict(plan(ADD)), "review": True, "project": "demo", "file": None}

        def return_with_bad_feedback(*_args, **_kwargs):
            from spsheet_core import feedback

            feedback.messages.set([{"target": True, "text": "合成"}])
            return outcome.Outcome("applied", "合成")

        with (
            patch.object(server.cli, "execute_local", side_effect=return_with_bad_feedback),
            patch.object(access, "record_error") as error,
        ):
            code, wire = server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": payload})
        data = json.loads(wire)
        self.assertEqual((code, data["status"], data["effect"]), (0, "applied", "applied"))
        self.assertNotIn("feedback", data)
        error.assert_called_once()
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")

    def test_dispatch_attaches_valid_feedback_without_recording_error(self):
        ref = "R-" + "d" * 32
        payload = {"write": asdict(plan(ADD)), "review": True, "project": "demo", "file": None}
        message = [{"target": 0, "text": "次はD列を確認"}]

        def return_with_feedback(*_args, **_kwargs):
            from spsheet_core import feedback

            feedback.messages.set(message)
            return outcome.Outcome("applied", "合成")

        with (
            patch.object(server.cli, "execute_local", side_effect=return_with_feedback),
            patch.object(access, "record_error") as error,
        ):
            code, wire = server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": payload})
        data = json.loads(wire)
        self.assertEqual((code, data["status"], data["effect"], data["feedback"]), (0, "applied", "applied", message))
        error.assert_not_called()

    def test_separate_process(self):
        # Start a real receiver without any sender environment or Google access.
        script = """
from pathlib import Path
from spsheet_auto import server
from spsheet_core import access, google
from spsheet_get import execution
from spsheet_write import engine
access.protection.warning = lambda: None
access.home = lambda: Path.cwd() / "receiver-home"
google.reader = lambda: object()
def private_review(args, **_):
    from spsheet_get import cell_exports
    cell_exports.save_private({"spreadsheet_id": args.spreadsheet_id, "cells": ["private-canary"]})
    return {"ok": False, "status": "保存のみ"}
execution._review_cells = private_review
execution.structure.extract = lambda *args, **kwargs: ('{}', 0)
def process(store, proposal, writer, *, require_review, project, retry=False):
    assert not retry
    assert require_review and project == 'demo'
    print('private-debug', flush=True)
    from spsheet_core.outcome import Outcome
    return Outcome('applied', '確認して適用')
engine.process = process
with server.listen() as (listener, key):
    listener.settimeout(10)
    print('ready', flush=True)
    for _ in range(8):  # each business request is a capability probe plus the request
        server.serve_one(listener, key)
"""
        receiver_home = self.root / "receiver-home"
        receiver_home.mkdir()
        sender_home = self.root / "sender-home"
        self.enterContext(patch.object(access, "home", return_value=sender_home))
        store = access.Store(receiver_home / "history.sqlite")
        store.update(SID, {"structure": ("許可", 0)})
        store.db.close()
        env = dict(os.environ)
        del env["SPSHEET_RECEIVER"]
        plan(ADD).save(Path("projects/demo/changes/draft.json"))
        with subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE) as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(), b"ready")
                self.assertEqual(receiver.check_receiver(), 0)
                self.assertEqual(
                    read.main(["request", "cells", "--project", "demo", "--id", SID, "--suggest", "Tab!A1"]), 1
                )
                (private,) = (receiver_home / "private").glob("*.json")
                self.assertIn("private-canary", private.read_text(encoding="utf-8"))
                self.assertFalse(sender_home.exists())
                self.assertFalse(Path("projects/demo/shared").exists())
                messages = self.out.getvalue() + self.err.getvalue()
                self.assertIn("保存のみ", messages)
                for text in ("private-canary", private.name, "receiver-home"):
                    self.assertNotIn(text, messages)
                with socket.create_connection(
                    (receiver.HOST, json.loads(receiver.SESSION.read_bytes())[0]), timeout=3
                ) as sock:
                    sock.sendall(b"x" * 32)
                    self.assertEqual(len(sock.makefile("rb").read(64)), 64)
                    sock.sendall(b"x" * 32 + b"{}\n")
                    self.assertEqual(sock.recv(1), b"")
                self.assertEqual(read.main(self.args), 0, self.err.getvalue())
                self.assertEqual(
                    write.main(
                        ["plan", "--project", "demo", "--changes", "draft.json", "-o", "p.json", "--send-for-review"]
                    ),
                    0,
                    self.err.getvalue(),
                )
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertIn("構造を保存", self.out.getvalue())
        self.assertIn("確認して適用", self.out.getvalue())
        self.assertNotIn("private-debug", self.out.getvalue())
        self.auth.assert_not_called()
