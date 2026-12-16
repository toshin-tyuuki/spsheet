"""Only synthetic proposals and isolated, authenticated loopback peers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from offline import OfflineProject
from spsheet_auto import server
from spsheet_core import access, outcome, projects, receiver
from spsheet_get import cli, execution
from spsheet_write import cli as writer
from test_changes import ADD, plan
from test_write import SID


ARTIFACT = {"project": "demo", "scope": "structure",
            "locator": "data/structure-20261215-123456-123456.json", "sha256": "e" * 64}


class TypedResults(OfflineProject):
    def setUp(self):
        super().setUp()
        self.args = ["request", "structure", SID, "--project", "demo", "--result-format=json"]

    def result(self, status):
        return super().result(status, SID)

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
            store = self.history()
            receipt = store.publication_receipt(store.find_attempt(ref)[0])
            self.assertEqual(receipt[-1], "CONFIRMED")
            if version == 1:
                self.assertNotIn("public_artifact_ref", data)
            else:
                self.assertEqual(data["public_artifact_ref"]["locator"], receipt[2])

    def test_header_mask_suggestion_requires_review_even_when_header_is_allowed(self):
        store = self.history()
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
            self.assertNotIn(flag, self.out.getvalue())

    def test_policy_change_after_publication_blocks_future_grant(self):
        def save(*args, **kwargs):
            execution.cell_exports.publish_bytes(args[0].output, b"{}", kwargs["before_publish"])
            store.update(SID, {"structure": ("禁止", 0)})
            return {"ok": True, "status": "saved"}
        store = self.history()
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
        store = self.history()
        store.update(SID, {"structure": ("許可", 0)})
        with patch.object(execution, "fetch_structure", side_effect=fail):
            self.assertEqual(cli.main(self.args), 3)
        self.assertEqual(self.result("published_unrecorded")["effect"], "published")
        self.assertEqual(store.db.execute("SELECT state FROM attempts").fetchone(), ("VISIBLE_UNCONFIRMED",))

    def test_json_publication_attempt_with_unclear_link_result_stays_pending(self):
        store = self.history()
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
        artifact = ARTIFACT.copy()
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
        for main, args, message in (
            (cli.main, [*self.args, "--private-canary"], ""),
            (cli.main, ["request", "unknown", "--result-format=json"], "依頼の種類"),
            (writer.main, ["plan", "--result-format=json"], "-o/--output"),
            (cli.main, self.args, "保存先"),
        ):
            failure = patch.object(projects, "json_path", side_effect=OSError(f"cannot access {self.folder}"))
            with self.subTest(args=args), (failure if args is self.args else nullcontext()):
                self.assertEqual(main(args), 2)
                if message:
                    self.assertIn(message, self.err.getvalue())
                self.result("invalid")

    def test_no_business_send_before_authenticated_capabilities(self):
        with patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}), \
                patch.object(receiver, "_session", return_value=(1234, b"synthetic")), \
                patch.object(receiver.socket, "create_connection", side_effect=TimeoutError), \
                patch.object(receiver, "_exchange") as exchange:
            self.assertEqual(outcome.run_json("read", lambda: receiver.submit({"read": "cells", "args": []})), 1)
            exchange.assert_not_called()
        self.assertEqual(self.result("connection_unconfirmed")["schema"], outcome.SCHEMA_V2)

    def test_busy_has_a_distinct_typed_result(self):
        with patch.object(access, "run", return_value=4):
            self.assertEqual(cli.main(self.args), 4)
        self.assertEqual(self.result("busy")["safe_next"], "ask_human_review")

    def test_failure_after_json_is_visible(self):
        self.history().update(SID, {"structure": ("許可", 0)})
        with patch.object(execution.google, "reader", return_value=object()), \
                patch.object(execution.structure, "extract", return_value=("{}", 0)), \
                patch.object(execution.cell_exports, "save_index", side_effect=OSError("private-canary")):
            self.assertEqual(cli.main(self.args), 3)
        self.assertEqual(len(list(Path("projects/demo/data").glob("*.json"))), 1)
        self.result("published_unrecorded")

    @contextmanager
    def loopback(self, count=2, peer=None):
        """Capture only authenticated wire envelopes, not nested dispatch(payload)."""
        seen = []
        dispatch = server.dispatch

        def record(request):
            if "capabilities" in request or "payload" in request:
                seen.append(request)
                if peer:
                    return peer(request)
            return dispatch(request)

        with (patch.object(server, "dispatch", record),
              patch.object(receiver, "enabled", return_value=True),
              patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}),
              server.listen() as (listener, key), ThreadPoolExecutor(max_workers=1) as pool):
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(count)])
            yield seen
            task.result()
        self.assertEqual(len(seen), count)

    def test_negotiated_loopback(self):
        # (peer version, expected probe order, generated result, exit code, displayed schema)
        released = outcome.Outcome("artifact_released", public_artifact_ref=ARTIFACT.copy())
        rejected = outcome.Outcome("rejected", "private-canary", reason="gas_release_acl")
        staged = outcome.Outcome("rejected", reason="protection", stage="admission")
        dispatch = server.dispatch

        def peer(request):
            if request.get("capabilities") and request.get("schema", v1) not in supported[version]:
                return 1, "unsupported"
            return dispatch(request)

        def run(_store, kind, args, report):
            report("private-canary")
            return 1 if result is None else outcome.finish(result)

        v1, v2, v3 = ("spsheet.result/1", "spsheet.result/2", "spsheet.result/3")
        supported = {v1: (v1,), v2: (v1, v2), v3: (v1, v2, v3)}
        for version, probes, result, code, displayed in (
            (v1, (v3, None, v2), released, 0, v1),
            (v2, (v3, None, v2), None, 1, v1),  # d1a5af8 peer: no v3 stage
            (v3, (v3,), released, 0, v2),
            (v3, (v3,), rejected, 1, v2),
            (v3, (v3,), staged, 1, v3),
        ):
            with self.subTest(version=version, displayed=displayed, code=code):
                with (self.loopback(len(probes) + 1, peer) as seen,
                      patch.object(execution, "execute", side_effect=run) as execute):
                    self.assertEqual(cli.main(self.args), code)
                execute.assert_called_once()
                self.assertEqual(seen[:-1], [dict(capabilities=True, schema=v) if v else {"capabilities": True}
                                             for v in probes])
                data = self.result("rejected" if code else "artifact_released")
                self.assertEqual(data["schema"], displayed)
                self.assertEqual(set(seen[-1]), {"schema", "payload", "request_ref"})
                self.assertEqual((seen[-1]["schema"], seen[-1]["request_ref"]), (version, data["request_ref"]))
                self.assertEqual(seen[-1]["payload"]["read"], "structure")
                if code == 0 and version != v1:
                    self.assertEqual(data["public_artifact_ref"], ARTIFACT)
                else:
                    self.assertNotIn("public_artifact_ref", data)
                self.assertEqual(data.get("reason"), result.reason if result is not None else None)
                self.assertEqual(data.get("stage"), "admission" if result is staged else None)

    def test_old_peer_receives_no_business_payload(self):
        with self.loopback(peer=lambda request: (1, "old")) as seen:
            self.assertEqual(cli.main(self.args), 1)
        self.assertEqual(seen, [{"capabilities": True, "schema": outcome.SCHEMA_V3}, {"capabilities": True}])
        self.assertEqual(self.result("unsupported")["safe_next"], "update_receiver")

    def test_legacy_retry_verdict_is_not_upgraded_without_new_evidence(self):
        def legacy(data):
            if data == {"capabilities": True}:
                return 0, outcome.SCHEMA
            if data.get("capabilities"):
                return ((0, outcome.SCHEMA_V2) if data["schema"] == outcome.SCHEMA_V2
                        else (1, "unsupported"))
            result = outcome.Outcome("duplicate", reason="retry_available")
            return 1, json.dumps(result.project("write", data["request_ref"], schema=outcome.SCHEMA_V2))

        payload = {"write": {}, "review": True, "project": "demo"}
        with self.loopback(4, legacy) as seen:
            self.assertEqual(outcome.run_json("write", lambda: receiver.submit(payload)), 1)
        data = self.result("duplicate")
        self.assertEqual([r["payload"] for r in seen if "payload" in r], [payload])
        self.assertEqual((data["schema"], data["history"], data["safe_next"]),
                         (outcome.SCHEMA_V2, "unverified", "ask_human_reconcile"))

    def test_wrong_ref_unknown_status_and_lost_reply_never_resend(self):
        exchange = receiver._exchange

        def fault(sock, stream, key, nonce, raw, timeout):
            answer = exchange(sock, stream, key, nonce, raw, timeout)
            request = json.loads(raw)
            if "capabilities" in request:
                return answer
            if bad == "disconnect":
                raise ConnectionError
            data = json.loads(answer[1])
            data["request_ref" if bad == "mismatch" else "status"] = bad
            return answer[0], json.dumps(data)

        for bad in ("mismatch", "unrecognized", "disconnect"):
            with self.subTest(bad=bad):
                with (self.loopback() as seen, patch.object(receiver, "_exchange", side_effect=fault) as call,
                      patch.object(execution, "execute", return_value=1) as execute):
                    self.assertEqual(cli.main(self.args), 3)
                self.assertEqual(call.call_count, 2)
                execute.assert_called_once()
                self.assertEqual(sum("payload" in item for item in seen), 1)
                self.assertEqual(self.result("unknown")["safe_next"], "ask_human_reconcile")

    def test_receiver_pre_execution_validation_returns_invalid_not_unknown(self):
        for payload in (
            {"read": "structure", "args": [SID, "--project", "missing-project"]},
            {"read": "structure", "args": [SID, "--project", "demo", "--output", "x.json"]},
            {"write": {}, "review": False, "project": "demo"},
            {"write": {"spreadsheet_id": SID}, "review": "no", "project": "demo"},
        ):
            with self.subTest(payload=payload):
                with self.loopback() as seen:
                    code = outcome.run_json("read" if "read" in payload else "write", lambda: receiver.submit(payload))
                self.assertEqual(code, 2)
                self.assertEqual(seen[-1]["payload"], payload)
                data = self.result("invalid")
                self.assertEqual((data["effect"], data["safe_next"]), ("none", "ask_human_review"))

    def test_gas_publication_uncertain_returns_publication_unknown(self):
        from spsheet_get import gas
        releases = Path("projects/demo/sources/standalone/releases")
        releases.mkdir(parents=True, exist_ok=True)
        bundle = gas.Bundle(spreadsheet_id=None, title="standalone", folder=self.folder,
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
