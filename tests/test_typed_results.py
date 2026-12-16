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

    def test_manual_header_receipt_matches_both_wire_versions(self):
        payload = {"spreadsheet_id": SID, "cells": [{"sheet": "Tab", "cell": "A1", "value": "private-canary"}]}
        args = ["--project", "demo", "--id", SID, "--suggest", "Tab!A1", "--result-format=json"]
        for version, schema in enumerate((outcome.SCHEMA, outcome.SCHEMA_V2), 1):
            ref = "R-" + str(version) * 32
            with patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, None)}):
                code, text = server.dispatch(dict(schema=schema, request_ref=ref,
                                                  payload={"read": "header", "args": args}))
            self.assertEqual(code, 0, text)
            data = json.loads(text)
            self.assertEqual((data["request_ref"], data["effect"]), (ref, "published"))
            self.assertNotIn("private-canary", text)
            store = access.Store(self.root / "history.sqlite")
            self.addCleanup(store.db.close)
            receipt = store.publication_receipt(store.find_attempt(ref)[0])
            self.assertEqual(receipt[-1], "CONFIRMED")
            if version == 1:
                self.assertNotIn("public_artifact_ref", data)
            else:
                self.assertEqual(data["public_artifact_ref"]["locator"], receipt[2])

    def test_header_mask_suggestion_requires_review_even_when_header_is_allowed(self):
        store = access.Store(self.root / "history.sqlite")
        self.addCleanup(store.db.close)
        store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        args = ["request", "header", "--project", "demo", "--id", SID,
                "--suggest", "Tab!A1:B1", "--mask-group", "test", "Tab!A1", "--result-format=json"]
        reviewed = {"ok": False, "declined": True, "status": "見送り"}
        with patch.object(execution, "_review_cells", return_value=reviewed) as review, \
                patch.object(execution.google, "reader") as reader:
            self.assertEqual(cli.main(args), 1)
        review.assert_called_once()
        reader.assert_not_called()
        self.result("declined")

    def test_invalid_typed_cli_has_no_verbatim_argument_echo(self):
        self.assertEqual(cli.main([*self.args, "--private-canary"]), 2)
        self.result("invalid")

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
            execution.cell_exports.publish_bytes(args[0].output, b"{}", kwargs["before_publish"])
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

    def test_private_exception_after_visibility_preserves_known_effect(self):
        def fail(*args, **kwargs):
            execution.cell_exports.publish_bytes(args[0].output, b"{}", kwargs["before_publish"])
            raise OSError("private-canary")
        store = access.Store(self.root / "history.sqlite")
        self.addCleanup(store.db.close)
        store.update(SID, {"structure": ("許可", 0)})
        with patch.object(execution, "fetch_structure", side_effect=fail):
            self.assertEqual(cli.main(self.args), 3)
        self.assertEqual(self.result("published_unrecorded")["effect"], "published")
        self.assertEqual(store.db.execute("SELECT state FROM attempts").fetchone(), ("VISIBLE_UNCONFIRMED",))

    def test_json_publication_attempt_with_unclear_link_result_stays_pending(self):
        store = access.Store(self.root / "history.sqlite")
        self.addCleanup(store.db.close)
        store.update(SID, {"structure": ("許可", 0)})
        with patch.object(execution.google, "reader", return_value=object()), \
                patch.object(execution.structure, "extract", return_value=("{}", 0)), \
                patch.object(execution.cell_exports.os, "link", side_effect=OSError("private-canary")):
            self.assertEqual(cli.main(self.args), 3)
        data = self.result("publication_unknown")
        self.assertEqual((data["effect"], data["stage"]), ("possibly_visible", "publish"))
        self.assertEqual(store.db.execute("SELECT state FROM publication_intents").fetchone(), ("PENDING",))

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

    def test_reason_is_a_fixed_code_only_added_to_v2(self):
        ref = "R-" + "d" * 32
        result = outcome.Outcome("rejected", "secret-canary", reason="google_bad_request")
        self.assertNotIn("reason", result.project("write", ref))
        projected = result.project("write", ref, schema=outcome.SCHEMA_V2)
        self.assertEqual(projected["reason"], "google_bad_request")
        self.assertNotIn("secret-canary", json.dumps(projected))
        with self.assertRaises(ValueError):
            outcome.Outcome("rejected", reason="free text")
        from gspread.exceptions import APIError
        from unittest.mock import Mock
        import sqlite3
        for exc, code in ((APIError(Mock(status_code=403)), "google_permission"),
                          (APIError(Mock(status_code=503)), "google_server"),
                          (sqlite3.OperationalError(), "history_db"), (TimeoutError(), "connection"),
                          (RuntimeError(), "internal")):
            with self.subTest(code=code):
                self.assertEqual(outcome.reason_for(exc), code)

    def test_public_locator_is_validated_and_only_added_to_v2(self):
        ref = "R-" + "d" * 32
        artifact = {"project": "demo", "scope": "structure",
                    "locator": "data/structure-20261215-123456-123456.json",
                    "sha256": "e" * 64}
        result = outcome.Outcome("artifact_released", public_artifact_ref=artifact)
        self.assertNotIn("public_artifact_ref", result.project("read", ref))
        projected = result.project("read", ref, schema=outcome.SCHEMA_V2)
        self.assertEqual(projected["public_artifact_ref"], artifact)
        self.assertEqual(projected["safe_next"], "use_public_artifact_ref")
        for locator in ("../private", "/private/file", "data/../private", r"data\file.json",
                        "data/structure.json", "shared/structure-20261215-123456-123456.json",
                        "sources/demo/releases/rel-" + "A" * 32):
            with self.subTest(locator=locator), self.assertRaises(ValueError):
                outcome.Outcome("artifact_released", public_artifact_ref={**artifact, "locator": locator})
        with self.assertRaises(ValueError):
            outcome.Outcome("applied", public_artifact_ref=artifact)
        with self.assertRaises(ValueError):
            outcome.Outcome("artifact_released", public_artifact_ref={**artifact, "scope": "cells"})
        with self.assertRaises(ValueError):
            outcome.Outcome("artifact_released", public_artifact_ref={**artifact, "project": "../demo"})
        header_ref = {**artifact, "scope": "header",
                      "locator": "shared/header-20261215-123456-123456-a1b2c3d4e5.json"}
        self.assertEqual(outcome.Outcome("artifact_released", public_artifact_ref=header_ref).public_artifact_ref,
                         header_ref)
        with self.assertRaises(ValueError):
            outcome.Outcome("artifact_released", public_artifact_ref={**header_ref, "locator": "shared/header.json"})
        cells_ref = {**artifact, "scope": "cells", "locator": "shared/approved-cells.json"}
        self.assertEqual(outcome.Outcome("artifact_released", public_artifact_ref=cells_ref).public_artifact_ref,
                         cells_ref)
        gas_ref = {**artifact, "scope": "gas",
                   "locator": "sources/spreadsheet-" + "f" * 64 + "/releases/rel-" + "a" * 32}
        self.assertEqual(outcome.Outcome("verified", public_artifact_ref=gas_ref).public_artifact_ref, gas_ref)

    def test_offline(self):
        plan(ADD).save(Path("proposal.json"))
        self.assertEqual(writer.main(["plan", "--changes", "proposal.json", "-o", "out.json",
                                      "--result-format=json"]), 0)
        self.result("proposal_saved")

    def test_invalid_json_arguments_keep_the_typed_result_shape(self):
        self.assertEqual(cli.main(["request", "unknown", "--result-format=json"]), 2)
        self.result("invalid")
        self.assertIn("依頼の種類", self.errors.getvalue())
        self.output.seek(0)
        self.output.truncate()
        self.errors.seek(0)
        self.errors.truncate()
        self.assertEqual(writer.main(["plan", "--result-format=json"]), 2)
        self.result("invalid")
        self.assertIn("-o/--output", self.errors.getvalue())
        self.output.seek(0)
        self.output.truncate()
        self.errors.seek(0)
        self.errors.truncate()
        with patch.object(projects, "json_path", side_effect=OSError(f"cannot access {self.root}")):
            self.assertEqual(cli.main(self.args), 2)
        self.result("invalid")
        self.assertIn("保存先", self.errors.getvalue())

    def test_no_business_send_before_authenticated_capabilities(self):
        with patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(receiver, "_session", return_value=(1234, b"synthetic")), \
                patch.object(receiver.socket, "create_connection", side_effect=TimeoutError), \
                patch.object(receiver, "_exchange") as exchange:
            self.assertEqual(outcome.run_json("read", lambda: receiver.submit({"read": "cells", "args": []})), 1)
            exchange.assert_not_called()
        self.assertEqual(self.result("connection_unconfirmed")["schema"], outcome.SCHEMA_V2)

    def test_busy_has_a_distinct_typed_result(self):
        with patch.object(receiver, "enabled", return_value=False), patch.object(access, "run", return_value=4):
            self.assertEqual(cli.main(self.args), 4)
        self.assertEqual(self.result("busy")["safe_next"], "ask_human_review")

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
            return outcome.finish(outcome.Outcome(
                "artifact_released", public_artifact_ref={
                    "project": "demo", "scope": "structure",
                    "locator": "data/structure-20261215-123456-123456.json",
                    "sha256": "e" * 64,
                }))
        seen = []
        dispatch = server.dispatch
        def record(request):
            seen.append(request)
            return dispatch(request)
        with patch.object(server, "dispatch", side_effect=record), \
                patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(execution, "execute", side_effect=lambda store, *a, **kw: run(*a, **kw)), \
                server.listen() as (listener, key), \
                ThreadPoolExecutor() as pool:
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
            self.assertEqual(cli.main(self.args), 0)
            task.result()
        self.assertEqual(self.result("artifact_released")["schema"], outcome.SCHEMA_V2, seen)
        self.assertEqual(json.loads(self.output.getvalue())["public_artifact_ref"]["locator"],
                         "data/structure-20261215-123456-123456.json")
        self.assertEqual(seen[0], {"capabilities": True, "schema": outcome.SCHEMA_V3})
        self.assertEqual(sum("payload" in item for item in seen), 1)

    def test_reason_survives_the_negotiated_loopback(self):
        def run(kind, args, report):
            return outcome.finish(outcome.Outcome("rejected", "private-canary", reason="gas_release_acl"))
        with patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(execution, "execute", side_effect=lambda store, *a, **kw: run(*a, **kw)), \
                server.listen() as (listener, key), \
                ThreadPoolExecutor() as pool:
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
            self.assertEqual(cli.main(self.args), 1)
            task.result()
        result = self.result("rejected")
        self.assertEqual((result["schema"], result["reason"]), (outcome.SCHEMA_V2, "gas_release_acl"))
        self.assertNotIn("private-canary", self.output.getvalue())

    def test_old_peer_receives_no_business_payload(self):
        with patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(server, "dispatch", return_value=(1, "old")) as dispatch, \
                server.listen() as (listener, key), ThreadPoolExecutor() as pool:
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
            self.assertEqual(cli.main(self.args), 1)
            task.result()
            self.assertEqual([call.args[0] for call in dispatch.call_args_list],
                             [{"capabilities": True, "schema": outcome.SCHEMA_V3}, {"capabilities": True}])
        self.result("unsupported")

    def test_v1_peer_receives_legacy_shape_after_v2_negotiation_declines(self):
        original = server.dispatch
        seen = []

        def v1_only(request):
            seen.append(request)
            if type(request) is dict and request.get("schema") in (outcome.SCHEMA_V2, outcome.SCHEMA_V3) and request.get("capabilities"):
                return 1, "unsupported"
            return original(request)

        def run(kind, args, report):
            return outcome.finish(outcome.Outcome("artifact_released", public_artifact_ref={
                "project": "demo", "scope": "structure",
                "locator": "data/structure-20261215-123456-123456.json",
                "sha256": "e" * 64,
            }))

        with patch.object(server, "dispatch", side_effect=v1_only), \
                patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(execution, "execute", side_effect=lambda store, *a, **kw: run(*a, **kw)), \
                server.listen() as (listener, key), ThreadPoolExecutor() as pool:
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(4)])
            self.assertEqual(cli.main(self.args), 0)
            task.result()
        result = self.result("artifact_released")
        self.assertEqual(result["schema"], outcome.SCHEMA)
        self.assertNotIn("public_artifact_ref", result)
        self.assertEqual(seen[3]["schema"], outcome.SCHEMA)

    def test_d1a5af8_v2_peer_still_receives_exactly_one_business_request(self):
        original = server.dispatch
        business = []

        def peer(request):
            if request.get("capabilities") and request.get("schema") == outcome.SCHEMA_V3:
                return 1, "unsupported"
            if "payload" in request:
                business.append(request["schema"])
            return original(request)

        with patch.object(server, "dispatch", side_effect=peer), \
                patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(execution, "execute", return_value=1), \
                server.listen() as (listener, key), ThreadPoolExecutor() as pool:
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(4)])
            self.assertEqual(cli.main(self.args), 1)
            task.result()
        self.assertEqual(business, [outcome.SCHEMA_V2])
        self.result("rejected")

    def test_legacy_retry_verdict_is_not_upgraded_without_new_evidence(self):
        business = []

        def legacy(_sock, _stream, _key, _nonce, raw, _timeout):
            data = json.loads(raw)
            if data == {"capabilities": True}:
                return 0, outcome.SCHEMA
            if data.get("capabilities"):
                return ((0, outcome.SCHEMA_V2) if data["schema"] == outcome.SCHEMA_V2
                        else (1, "unsupported"))
            business.append(data)
            result = outcome.Outcome("duplicate", reason="retry_available")
            return 1, json.dumps(result.project("write", data["request_ref"], schema=outcome.SCHEMA_V2))

        with patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(receiver, "_session", return_value=(1, b"")), \
                patch.object(receiver.socket, "create_connection"), patch.object(receiver, "_authenticate"), \
                patch.object(receiver, "_exchange", side_effect=legacy):
            payload = {"write": {}, "review": True, "project": "demo"}
            self.assertEqual(outcome.run_json("write", lambda: receiver.submit(payload)), 1)
        data = self.result("duplicate")
        self.assertEqual(len(business), 1)
        self.assertEqual((data["schema"], data["history"], data["safe_next"]),
                         (outcome.SCHEMA_V2, "unverified", "ask_human_reconcile"))

    def test_wrong_ref_unknown_status_and_lost_reply_never_resend(self):
        for bad in ("mismatch", "unrecognized", "disconnect"):
            with self.subTest(bad=bad):
                self.output.seek(0)
                self.output.truncate()
                def exchange(sock, stream, key, nonce, raw, timeout):
                    if json.loads(raw) == {"capabilities": True, "schema": outcome.SCHEMA_V3}:
                        return 0, outcome.SCHEMA_V3
                    if bad == "disconnect":
                        raise ConnectionError
                    data = outcome.Outcome("artifact_released").project(
                        "read", json.loads(raw)["request_ref"], schema=outcome.SCHEMA_V3)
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

    def test_receiver_pre_execution_validation_returns_invalid_not_unknown(self):
        for payload in (
            {"read": "structure", "args": [SID, "--project", "missing-project"]},
            {"read": "structure", "args": [SID, "--project", "demo", "--output", "x.json"]},
            {"write": {}, "review": False, "project": "demo"},
            {"write": {"spreadsheet_id": SID}, "review": "no", "project": "demo"},
        ):
            with self.subTest(payload=payload):
                self.output.seek(0)
                self.output.truncate()
                self.errors.seek(0)
                self.errors.truncate()
                with patch.object(receiver, "enabled", return_value=True), \
                        patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                        server.listen() as (listener, key), ThreadPoolExecutor() as pool:
                    listener.settimeout(3)
                    task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
                    code = outcome.run_json("read" if "read" in payload else "write",
                                            lambda p=payload: receiver.submit(p))
                    task.result()
                self.assertEqual(code, 2)
                data = self.result("invalid")
                self.assertEqual(data["effect"], "none")
                self.assertEqual(data["safe_next"], "ask_human_review")

    def test_v3_stage_survives_one_business_request(self):
        def run(*_args, **_kwargs):
            return outcome.finish(outcome.Outcome("rejected", reason="protection", stage="admission"))
        with patch.object(receiver, "enabled", return_value=True), \
                patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(execution, "execute", side_effect=run) as operate, \
                server.listen() as (listener, key), ThreadPoolExecutor() as pool:
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(2)])
            self.assertEqual(cli.main(self.args), 1)
            task.result()
        operate.assert_called_once()
        data = self.result("rejected")
        self.assertEqual((data["schema"], data["stage"], data["reason"]),
                         (outcome.SCHEMA_V3, "admission", "protection"))

    def test_gas_publication_uncertain_returns_publication_unknown(self):
        from spsheet_get import gas
        releases = Path("projects/demo/sources/standalone/releases")
        releases.mkdir(parents=True, exist_ok=True)
        bundle = gas.Bundle(spreadsheet_id=None, title="standalone", folder=self.root,
                            disclosure="limited", label="standalone", results=[], skipped=[])

        def uncertain(_store, _project, _bundle, _pseudonyms, *, publisher=None):
            publisher(releases / ("rel-" + "a" * 32), "b" * 64, lambda: None)
            raise gas.PublicationUncertain("uncertain")

        with patch.object(gas, "review", return_value=bundle), \
                patch.object(execution, "publish_gas", side_effect=uncertain):
            code = cli.main(["request", "gas", "--project", "demo", "--standalone", "--result-format=json"])
        self.assertEqual(code, 3)
        data = self.result("publication_unknown")
        self.assertEqual(data["effect"], "possibly_visible")
        self.assertEqual(data["safe_next"], "ask_human_reconcile")
