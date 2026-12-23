"""Only synthetic proposals and isolated, authenticated loopback peers."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_auto import server
from spsheet_core import access, outcome, projects, receiver
from spsheet_get import cli, execution
from spsheet_write import cli as writer
from test_changes import ADD, plan
from test_write import SID

ARTIFACT = {
    "project": "demo",
    "scope": "structure",
    "locator": "data/structure-20261215-123456-123456.json",
    "sha256": "e" * 64,
}


class TypedResults(OfflineProject):
    def setUp(self):
        super().setUp()
        self.args = ["request", "structure", SID, "--project", "demo", "--result-format=json"]

    def result(self, status):
        return super().result(status, SID)

    def test_explicit_denials_with_and_without_blank_publication(self):
        args = [
            "request",
            "cells",
            "--project",
            "demo",
            "--id",
            SID,
            "--suggest",
            "Tab!A1:C1",
            "--suggest",
            "Tab!B1",
            "--result-format=json",
        ]
        blank = dict(sheet="Tab", cell="A1", source="blank", value_type="blank", value=None, display_value="")
        payload = dict(format_version=2, spreadsheet_id=SID, cells=[blank])
        self.assertEqual(
            execution.structure.parse_reviewed_cells_document(json.dumps(payload).encode(), SID)["cells"], [blank]
        )
        for bad in (dict(blank, value=0), dict(blank, source="formula"), dict(blank, display_value="private-canary")):
            with self.assertRaises(ValueError):
                execution.structure.parse_reviewed_cells_document(json.dumps(dict(payload, cells=[bad])).encode(), SID)
        for publish in (True, False):
            review = {
                "ok": publish,
                "denied": {("Tab", 1, 2)},
                "declined": not publish,
                "status": "見送り",
                "release": (payload, None),
            }
            with self.loopback(), patch.object(execution, "_review_cells", return_value=review):
                self.assertEqual(cli.main(args), 0 if publish else 1)
            data = self.result("artifact_released" if publish else "declined")
            self.assertEqual(data["denied_cells"], [[1, "B1"]])
            self.assertEqual(data["skipped_cells"], [[1, "C1"]] if publish else [[1, "A1"], [1, "C1"]])
            self.assertEqual(data["unselected_count"], 2 if publish else 3)
        _, parsed = execution.read_request("cells", args[2:])
        for key in (("Tab", 1, 1), ("private-canary", 1, 2)):
            with self.assertRaises(execution.Rejected):
                execution._denied_cells(parsed, payload, {key})

    def test_conditional_mask_validation(self):
        args = ["--project", "demo", "--id", SID, "--suggest", "Tab!A1:C1", "--mask-if", "生徒"]
        _, parsed = execution.read_request("cells", args + ["Tab!A1", "正規表現", "^N[0-9]{7}$"])
        self.assertEqual(parsed.mask_rules[0][1:], ("生徒", "正規表現", "^N[0-9]{7}$"))
        for bad in (["Tab!A2", "完全一致", "N"], ["Tab!A1", "正規表現", "("], ["Tab!A1", "別", "N"]):
            with self.assertRaises(execution.Rejected):
                execution.read_request("cells", args + bad)

    def test_feedback_bound_to_one_request(self):
        from spsheet_core import feedback

        message = [{"target": 0, "text": "次はD列を確認"}]

        def review(*args, **kwargs):
            feedback.messages.set(message)
            return None

        with self.loopback(), patch.object(execution, "_choose_structure_disclosure", side_effect=review):
            self.assertEqual(cli.main(self.args), 1)
            self.assertEqual(self.result("declined")["feedback"], message)
        self.assertIsNone(feedback.messages.get())
        for invalid in (message * 2, [{"target": True, "text": "x"}], [{"target": 0, "text": "x" * 501}]):
            with self.assertRaises(ValueError):
                outcome.Outcome("declined", feedback=invalid)

    def test_manual_header_receipt_matches_wire_result(self):
        payload = {"spreadsheet_id": SID, "cells": [{"sheet": "Tab", "cell": "A1", "value": "private-canary"}]}
        args = ["--project", "demo", "--id", SID, "--suggest", "Tab!A1", "--result-format=json"]
        ref = "R-" + "1" * 32
        with patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, None)}):
            code, text = server.dispatch(
                dict(schema=outcome.SCHEMA, request_ref=ref, payload={"read": "header", "args": args})
            )
        self.assertEqual(code, 0, text)
        data = json.loads(text)
        self.assertEqual((data["request_ref"], data["effect"]), (ref, "published"))
        self.assertNotIn("private-canary", text)
        store = self.history()
        receipt = store.publication_receipt(store.find_attempt(ref)[0])
        self.assertEqual(receipt[-1], "CONFIRMED")
        self.assertEqual(data["public_artifact_ref"]["locator"], receipt[2])

    def test_header_mask_suggestion_requires_review_even_when_header_is_allowed(self):
        store = self.history()
        store.update(SID, {"header": ("許可", 0)}, headers=[(0, 1, 1, 2)])
        args = [
            "request",
            "header",
            "--project",
            "demo",
            "--id",
            SID,
            "--suggest",
            "Tab!A1:B1",
            "--mask-group",
            "test",
            "Tab!A1",
            "--result-format=json",
        ]
        reviewed = {"ok": False, "declined": True, "status": "見送り"}
        with (
            patch.object(execution, "_review_cells", return_value=reviewed) as review,
            patch.object(execution.google, "reader") as reader,
        ):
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
        with (
            patch.object(execution, "_choose_structure_disclosure", return_value=decision),
            patch.object(execution, "fetch_structure", side_effect=save),
        ):
            self.assertEqual(cli.main(self.args), 0)
        result = self.result("artifact_released")
        self.assertEqual(result["grant_result"], "conflict")
        self.assertEqual(store.mode(SID, "structure"), "禁止")
        self.assertEqual(
            store.db.execute("SELECT state FROM attempts WHERE request_ref=?", (result["request_ref"],)).fetchone(),
            ("PUBLISHED",),
        )

    def test_history_failure_never_saves_future_grant(self):
        import sqlite3

        decision = dict(disclosure="limited", grant=("許可", 0))
        with (
            patch.object(execution, "_choose_structure_disclosure", return_value=decision),
            patch.object(execution, "fetch_structure", return_value={"ok": True, "status": "saved"}),
            patch.object(access.Store, "log", side_effect=sqlite3.OperationalError),
            patch.object(access.Store, "compare_update") as update,
        ):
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
        # Only fail the artifact link, not creation of the project ID on POSIX.
        projects.project_id(self.project, create=True)
        store = self.history()
        store.update(SID, {"structure": ("許可", 0)})
        with (
            patch.object(execution.google, "reader", return_value=object()),
            patch.object(execution.structure, "extract", return_value=("{}", 0)),
            patch.object(execution.cell_exports.os, "link", side_effect=OSError("private-canary")),
        ):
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
        self.assertEqual(
            outcome.Outcome("verified", release_handle=handle).project("read", ref)["release_handle"], handle
        )

    def test_reason_is_a_fixed_code(self):
        ref = "R-" + "d" * 32
        result = outcome.Outcome("rejected", "secret-canary", reason="google_bad_request")
        projected = result.project("write", ref)
        self.assertEqual(projected["reason"], "google_bad_request")
        # A semantic duplicate stops the send; the next step is reconciling history, not a new review.
        stopped = outcome.Outcome("rejected", reason="already_submitted", stage="revalidate").project("write", ref)
        self.assertEqual((stopped["safe_next"], stopped["history"]), ("ask_human_reconcile", "unverified"))
        self.assertNotIn("secret-canary", json.dumps(projected))
        with self.assertRaises(ValueError):
            outcome.Outcome("rejected", reason="free text")
        import sqlite3
        from unittest.mock import Mock

        from gspread.exceptions import APIError

        for exc, code in (
            (APIError(Mock(status_code=403)), "google_permission"),
            (APIError(Mock(status_code=503)), "google_server"),
            (sqlite3.OperationalError(), "history_db"),
            (TimeoutError(), "connection"),
            (RuntimeError(), "internal"),
        ):
            with self.subTest(code=code):
                self.assertEqual(outcome.reason_for(exc), code)

    def test_public_locator_is_validated(self):
        ref = "R-" + "d" * 32
        artifact = ARTIFACT.copy()
        result = outcome.Outcome("artifact_released", public_artifact_ref=artifact)
        projected = result.project("read", ref)
        self.assertEqual(projected["public_artifact_ref"], artifact)
        self.assertEqual(projected["safe_next"], "use_public_artifact_ref")
        for locator in (
            "../private",
            "/private/file",
            "data/../private",
            r"data\file.json",
            "data/structure.json",
            "shared/structure-20261215-123456-123456.json",
            "sources/demo/releases/rel-" + "A" * 32,
        ):
            with self.subTest(locator=locator), self.assertRaises(ValueError):
                outcome.Outcome("artifact_released", public_artifact_ref={**artifact, "locator": locator})
        with self.assertRaises(ValueError):
            outcome.Outcome("applied", public_artifact_ref=artifact)
        with self.assertRaises(ValueError):
            outcome.Outcome("artifact_released", public_artifact_ref={**artifact, "scope": "cells"})
        with self.assertRaises(ValueError):
            outcome.Outcome("artifact_released", public_artifact_ref={**artifact, "project": "../demo"})
        header_ref = {**artifact, "scope": "header", "locator": "shared/header-20261215-123456-123456-a1b2c3d4e5.json"}
        self.assertEqual(
            outcome.Outcome("artifact_released", public_artifact_ref=header_ref).public_artifact_ref, header_ref
        )
        with self.assertRaises(ValueError):
            outcome.Outcome("artifact_released", public_artifact_ref={**header_ref, "locator": "shared/header.json"})
        cells_ref = {**artifact, "scope": "cells", "locator": "shared/approved-cells.json"}
        self.assertEqual(
            outcome.Outcome("artifact_released", public_artifact_ref=cells_ref).public_artifact_ref, cells_ref
        )
        gas_ref = {
            **artifact,
            "scope": "gas",
            "locator": "sources/spreadsheet-" + "f" * 64 + "/releases/rel-" + "a" * 32,
        }
        self.assertEqual(outcome.Outcome("verified", public_artifact_ref=gas_ref).public_artifact_ref, gas_ref)

    def test_offline(self):
        plan(ADD).save(Path("proposal.json"))
        self.assertEqual(
            writer.main(["plan", "--changes", "proposal.json", "-o", "out.json", "--result-format=json"]), 0
        )
        self.result("proposal_saved")

    def test_read_requires_target_and_project_before_dispatch(self):
        project = ["--project", "demo"]
        target = ["--id", SID]
        area = ["--suggest", "Tab!A1"]
        cases = [
            ("structure", [SID], "--project"),
            ("structure", project, "spreadsheet_id"),
            ("gas", target, "--project"),
            ("gas", project, "--standalone"),
            ("gas", project + target + ["--standalone"], "--standalone"),
        ]
        for kind in ("header", "cells"):
            cases.extend(
                [
                    (kind, target + area, "--project"),
                    (kind, project + area, "--id"),
                    (kind, project + target + ["--reason", "private-canary"], "--suggest"),
                ]
            )
        with patch.object(receiver, "enabled") as enabled, patch.object(execution, "run") as run:
            for kind, args, flag in cases:
                with self.subTest(kind=kind, flag=flag):
                    self.assertEqual(cli.main(["request", kind, *args, "--result-format=json"]), 2)
                    self.assertIn(flag if flag != "spreadsheet_id" else "structure", self.err.getvalue())
                    data = self.result("invalid")
                    self.assertEqual((data["stage"], data["reason"]), ("prepare", "read_arguments_invalid"))
                    self.assertEqual(data["safe_next"], "correct_arguments")
            enabled.assert_not_called()
            run.assert_not_called()

    def test_structure_format_range_hint_is_not_header_or_cells_hint(self):
        for extra in (["--format-range", "Tab!A1:B2:C3"], ["--no-formats", "--format-range", "Tab!A1"]):
            with self.subTest(extra=extra):
                self.assertEqual(
                    cli.main(["request", "structure", SID, "--project", "demo", *extra, "--result-format=json"]), 2
                )
                data = self.result("invalid")
                self.assertEqual(data["safe_next"], "correct_arguments")
                self.assertIn("--format-range", data["hint"])
                self.assertNotIn("--suggest", data["hint"])

    def test_suggestion_diagnostics_preserve_limits_and_field_names(self):
        for option, args, field in (
            ("--suggest", ["Tab!A1:A201"], "200"),
            ("--mask-group", ["private-canary", "Tab!B1"], "--mask-group"),
            ("--range-note", ["Tab!B1", "private-canary"], "--range-note"),
        ):
            with self.subTest(field=field):
                cli.main(
                    [
                        "request",
                        "cells",
                        "--project",
                        "demo",
                        "--id",
                        SID,
                        "--suggest",
                        "Tab!A1",
                        option,
                        *args,
                        "--result-format=json",
                    ]
                )
                result = self.result("invalid")
                self.assertEqual(result["safe_next"], "correct_arguments")
                self.assertIn(field, result["hint"])

    def test_correction_is_limited_to_local_input_validation(self):
        for command, status, stage, reason in (
            ("write", "invalid", "prepare", "read_arguments_invalid"),
            ("read", "invalid", "prepare", "request_invalid"),
            ("read", "invalid", "execute", "read_arguments_invalid"),
            ("read", "unknown", "prepare", "read_arguments_invalid"),
        ):
            result = outcome.Outcome(status, stage=stage, reason=reason).project(command, "R-" + "1" * 32)
            self.assertNotEqual(result["safe_next"], "correct_arguments")

    def test_invalid_json_arguments_keep_the_typed_result_shape(self):
        for main, args, message in (
            (cli.main, [*self.args, "--private-canary"], ""),
            (cli.main, ["request", "unknown", "--result-format=json"], "依頼の種類"),
            (writer.main, ["plan", "--result-format=json"], "-o/--output"),
            (cli.main, self.args, "保存先"),
        ):
            failure = patch.object(projects, "json_path", side_effect=OSError(f"cannot access {self.folder}"))
            with self.subTest(args=args), failure if args is self.args else nullcontext():
                self.assertEqual(main(args), 2)
                if message:
                    self.assertIn(message, self.err.getvalue())
                self.result("invalid")

    def test_no_business_send_before_authenticated_capabilities(self):
        with (
            patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}),
            patch.object(receiver, "_session", return_value=(1234, b"synthetic")),
            patch.object(receiver.socket, "create_connection", side_effect=TimeoutError),
            patch.object(receiver, "_exchange") as exchange,
        ):
            self.assertEqual(outcome.run_json("read", lambda: receiver.submit({"read": "cells", "args": []})), 1)
            exchange.assert_not_called()
        self.assertEqual(self.result("connection_unconfirmed")["schema"], outcome.SCHEMA)

    def test_busy_has_a_distinct_typed_result(self):
        with patch.object(access, "run", return_value=4):
            self.assertEqual(cli.main(self.args), 4)
        self.assertEqual(self.result("busy")["safe_next"], "ask_human_review")

    def test_failure_after_json_is_visible(self):
        self.history().update(SID, {"structure": ("許可", 0)})
        with (
            patch.object(execution.google, "reader", return_value=object()),
            patch.object(execution.structure, "extract", return_value=("{}", 0)),
            patch.object(execution.cell_exports, "save_index", side_effect=OSError("private-canary")),
        ):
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

        with (
            patch.object(server, "dispatch", record),
            patch.object(receiver, "enabled", return_value=True),
            patch.dict(receiver.os.environ, {"SPSHEET_RECEIVER": "1"}),
            server.listen() as (listener, key),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            listener.settimeout(3)
            task = pool.submit(lambda: [server.serve_one(listener, key) for _ in range(count)])
            yield seen
            task.result()
        self.assertEqual(len(seen), count)

    def test_loopback_result_matches_local_projection(self):
        released = outcome.Outcome("artifact_released", public_artifact_ref=ARTIFACT.copy())
        rejected = outcome.Outcome("rejected", "private-canary", reason="gas_release_acl")
        staged = outcome.Outcome("rejected", reason="protection", stage="admission")

        def run(_store, kind, args, report):
            report("private-canary")
            return result

        for result, code in ((released, 0), (rejected, 1), (staged, 1)):
            with self.subTest(status=result.status, reason=result.reason):
                with self.loopback() as seen, patch.object(execution, "execute", side_effect=run) as execute:
                    self.assertEqual(cli.main(self.args), code)
                execute.assert_called_once()
                self.assertEqual(seen[0], {"capabilities": True})
                data = self.result(result.status)
                self.assertEqual(data["schema"], outcome.SCHEMA)
                self.assertEqual(set(seen[-1]), {"schema", "payload", "request_ref"})
                self.assertEqual((seen[-1]["schema"], seen[-1]["request_ref"]), (outcome.SCHEMA, data["request_ref"]))
                self.assertEqual(seen[-1]["payload"]["read"], "structure")
                self.assertEqual(data.get("public_artifact_ref"), result.public_artifact_ref)
                self.assertEqual(data.get("reason"), result.reason)
                self.assertEqual(data.get("stage"), result.stage)
                self.assertNotIn("private-canary", json.dumps(data))

    def test_subset_numbers_must_match_original_on_wire(self):
        from test_changes import op

        proposal = plan(ADD, op("write", range="A1", values=[[1]]))
        reply = outcome.Outcome(
            "applied_subset", proposed_count=2, selected_count=1, unselected_count=1, applied_ops=[2]
        )

        def answer(request):
            if "capabilities" in request:
                return 0, outcome.SCHEMA
            data = reply.project("write", request["request_ref"])
            data.update(override)
            return 0, json.dumps(data)

        for override in (
            {},
            {"applied_ops": [True]},
            {"applied_ops": [0]},
            {"proposed_count": 3, "unselected_count": 2},
            {"applied_ops": None},
            {"denied_ops": [2]},
        ):
            with self.subTest(override=override), self.loopback(peer=answer):
                outcome.run_json("write", lambda: writer.send(proposal))
                if override:
                    self.assertEqual(self.result("unknown")["safe_next"], "ask_human_reconcile")
                else:
                    self.assertEqual(self.result("applied_subset")["applied_ops"], [2])

    def test_invalid_supplementary_feedback_keeps_receiver_result(self):
        from test_changes import op

        proposal = plan(ADD, op("write", range="A1", values=[[1]]))
        reply = outcome.Outcome(
            "applied_subset", proposed_count=2, selected_count=1, unselected_count=1, applied_ops=[2]
        )

        def answer(request):
            if "capabilities" in request:
                return 0, outcome.SCHEMA
            data = reply.project("write", request["request_ref"])
            data["feedback"] = override
            return 0, json.dumps(data)

        for override in (
            [{"target": 3, "text": "対象外"}],
            [{"target": True, "text": "合成"}],
            [{"target": 0, "text": "x" * 501}],
            None,
        ):
            with (
                self.subTest(feedback=override),
                patch.object(access, "record_error") as error,
                self.loopback(peer=answer),
            ):
                outcome.run_json("write", lambda: writer.send(proposal))
                data = self.result("applied_subset")
            self.assertEqual(data["applied_ops"], [2])
            self.assertNotIn("feedback", data)
            error.assert_called_once()
            self.assertEqual(error.call_args.kwargs.get("stage"), "reconcile")

    def test_local_typed_result_is_returned_directly_by_invoke(self):
        def invoke():
            return outcome.Outcome("applied")

        with patch.object(access, "record_error") as error:
            code = outcome.run_json("write", invoke)
        self.assertEqual(code, 0)
        data = self.result("applied")
        self.assertEqual((data["status"], data["effect"], data["safe_next"]), ("applied", "applied", "none"))
        error.assert_not_called()

    def test_unsettled_failure_in_invoke_becomes_unknown_never_applied(self):
        # An exception before invoke returns an Outcome settled nothing, even
        # though a result object was built along the way.
        def invoke():
            outcome.Outcome("applied")
            raise RuntimeError("private-canary")

        with patch.object(access, "record_error") as error:
            code = outcome.run_json("write", invoke)
        self.assertEqual(code, 3)
        data = self.result("unknown")
        self.assertEqual((data["effect"], data["safe_next"]), ("unknown", "ask_human_reconcile"))
        error.assert_called_once()
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")
        self.assertNotIn("private-canary", self.err.getvalue())

    def test_local_typed_result_maps_pre_finish_stops_without_disclosure(self):
        def system_exit():
            print("private-canary")
            print("private-canary", file=sys.stderr, flush=True)
            raise SystemExit(2)

        with patch.object(access, "record_error") as error:
            code = outcome.run_json("write", system_exit)
        self.assertEqual(code, 2)
        data = self.result("invalid")
        self.assertEqual((data["effect"], data["safe_next"]), ("none", "ask_human_review"))
        error.assert_not_called()

        def interrupt():
            raise KeyboardInterrupt("private-canary")

        with patch.object(access, "record_error") as error:
            code = outcome.run_json("write", interrupt)
        self.assertEqual(code, 3)
        data = self.result("unknown")
        self.assertEqual(
            (data["effect"], data["history"], data["safe_next"]), ("unknown", "unverified", "ask_human_reconcile")
        )
        self.assertEqual((data["reason"], data["stage"]), ("interrupted", "execute"))
        error.assert_called_once()
        self.assertEqual(error.call_args.args[0].__class__, KeyboardInterrupt)
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")

    def test_local_typed_result_survives_invalid_supplementary_feedback(self):
        def invoke():
            from spsheet_core import feedback

            feedback.messages.set([{"target": True, "text": "合成"}])
            return outcome.Outcome("applied")

        with patch.object(access, "record_error") as error:
            code = outcome.run_json("write", invoke)
        self.assertEqual(code, 0)
        data = self.result("applied")
        self.assertEqual(data["status"], "applied")
        self.assertNotIn("feedback", data)
        error.assert_called_once()
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")

    def test_attach_feedback_preserves_the_settled_result(self):
        from spsheet_core import feedback

        preset = [{"target": 0, "text": "元の補足"}]
        valid = [{"target": 0, "text": "次はD列を確認"}]
        ref = "R-" + "e" * 32
        # No supplementary notes: the settled feedback is kept and nothing is recorded.
        settled = outcome.Outcome("applied", feedback=preset)
        for empty in (None, []):
            token = feedback.messages.set(empty)
            try:
                with patch.object(access, "record_error") as error:
                    self.assertIs(outcome.attach_feedback(settled), settled)
            finally:
                feedback.messages.reset(token)
            error.assert_not_called()
            self.assertEqual(settled.feedback, preset)
        # Valid notes are attached to the same settled result and projected unchanged.
        token = feedback.messages.set(valid)
        try:
            with patch.object(access, "record_error") as error:
                self.assertIs(outcome.attach_feedback(settled), settled)
        finally:
            feedback.messages.reset(token)
        error.assert_not_called()
        self.assertEqual(settled.project("write", ref)["feedback"], valid)
        # Invalid notes are recorded once and ignored: identity, status and prior feedback survive.
        settled = outcome.Outcome("applied", feedback=preset)
        token = feedback.messages.set([{"target": True, "text": "private-canary"}])
        try:
            with patch.object(access, "record_error") as error:
                self.assertIs(outcome.attach_feedback(settled), settled)
        finally:
            feedback.messages.reset(token)
        error.assert_called_once()
        self.assertEqual(error.call_args.kwargs.get("stage"), "execute")
        self.assertEqual((settled.status, settled.code, settled.effect), ("applied", 0, "applied"))
        self.assertEqual(settled.feedback, preset)
        self.assertNotIn("private-canary", json.dumps(settled.project("write", ref)))
        # Interruption is not supplementary-note handling: it must propagate.
        token = feedback.messages.set(valid)
        try:
            for failure in (KeyboardInterrupt(), SystemExit(2)):
                with (
                    self.subTest(failure=type(failure).__name__),
                    patch.object(feedback, "validate", side_effect=failure),
                ):
                    with self.assertRaises(type(failure)):
                        outcome.attach_feedback(settled)
        finally:
            feedback.messages.reset(token)
        self.assertEqual(settled.feedback, preset)

    def test_invalid_result_is_projected_once_for_hint_and_output(self):
        calls = []
        original = outcome.Outcome.project

        def counting(result, command, ref):
            calls.append((command, ref))
            return original(result, command, ref)

        def invoke():
            return outcome.Outcome("invalid", reason="read_arguments_invalid", stage="prepare", hint="固定ヒント")

        with patch.object(outcome.Outcome, "project", counting):
            code = outcome.run_json("read", invoke)
        self.assertEqual(code, 2)
        self.assertEqual(len(calls), 1)
        self.assertIn("固定ヒント", self.err.getvalue())
        self.assertEqual(self.result("invalid")["hint"], "固定ヒント")

    def test_other_version_receives_no_business_payload(self):
        for answer in ((1, "old"), (0, "spsheet.result/3")):
            with self.subTest(answer=answer):
                with self.loopback(1, peer=lambda request: answer) as seen:
                    self.assertEqual(cli.main(self.args), 1)
                self.assertEqual(seen, [{"capabilities": True}])
                self.assertEqual(self.result("unsupported")["safe_next"], "update_receiver")
                # Display text does not skip the check.
                with self.loopback(1, peer=lambda request: answer) as seen:
                    self.assertEqual(cli.main(self.args[:-1]), 1)
                self.assertEqual(seen, [{"capabilities": True}])
                self.assertIn("版が異なります", self.err.getvalue())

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
                with (
                    self.loopback() as seen,
                    patch.object(receiver, "_exchange", side_effect=fault) as call,
                    patch.object(execution, "execute", return_value=1) as execute,
                ):
                    self.assertEqual(cli.main(self.args), 3)
                self.assertEqual(call.call_count, 2)
                execute.assert_called_once()
                self.assertEqual(sum("payload" in item for item in seen), 1)
                self.assertEqual(self.result("unknown")["safe_next"], "ask_human_reconcile")

    def test_receiver_pre_execution_validation_returns_invalid_not_unknown(self):
        for payload in (
            {"read": "structure", "args": [SID, "--project", "missing-project"]},
            {"read": "structure", "args": [SID, "--project", "demo", "--output", "x.json"]},
            {"write": {}, "review": False, "project": "demo", "file": None},
            {"write": {"spreadsheet_id": SID}, "review": "no", "project": "demo", "file": None},
        ):
            with self.subTest(payload=payload):
                with self.loopback() as seen:
                    code = outcome.run_json("read" if "read" in payload else "write", lambda: receiver.submit(payload))
                self.assertEqual(code, 2)
                self.assertEqual(seen[-1]["payload"], payload)
                data = self.result("invalid")
                self.assertEqual((data["effect"], data["safe_next"]), ("none", "ask_human_review"))

    def test_gas_publication_stopped_by_a_policy_fence_keeps_its_reason(self):
        from spsheet_get import gas

        bundle = gas.Bundle(
            spreadsheet_id=None,
            title="standalone",
            folder=self.folder,
            disclosure="limited",
            label="standalone",
            results=[],
            skipped=[],
        )

        def revoked(*_args):
            raise execution.Rejected("許可が変更されました．", "policy_changed")

        gas.private_root(self.project).mkdir(parents=True, exist_ok=True)
        with (
            patch.object(gas, "verify_release_acl", return_value=True),
            self.assertRaises(gas.PublicationRejected) as stopped,
        ):
            gas.publish(self.project, bundle, None, publisher=revoked)
        self.assertEqual(stopped.exception.reason, "policy_changed")
        self.assertEqual(list(Path("projects/demo/sources/standalone/releases").iterdir()), [])

    def test_gas_publication_uncertain_returns_publication_unknown(self):
        from spsheet_get import gas

        releases = Path("projects/demo/sources") / gas.STANDALONE / "releases"
        releases.mkdir(parents=True, exist_ok=True)
        bundle = gas.Bundle(
            spreadsheet_id=None,
            title=gas.STANDALONE,
            folder=self.folder,
            disclosure="limited",
            label=gas.STANDALONE,
            results=[],
            skipped=[],
        )

        def uncertain(_project, _bundle, _pseudonyms, *, publisher=None):
            publisher(releases / ("rel-" + "a" * 32), "b" * 64, lambda: None)
            raise gas.PublicationUncertain("uncertain")

        with patch.object(gas, "review", return_value=bundle), patch.object(gas, "publish", side_effect=uncertain):
            code = cli.main(["request", "gas", "--project", "demo", "--standalone", "--result-format=json"])
        self.assertEqual(code, 3)
        data = self.result("publication_unknown")
        self.assertEqual(data["effect"], "possibly_visible")
        self.assertEqual(data["safe_next"], "ask_human_reconcile")
