"""Contracts for formatting/borders/validation/conditional, remote GAS base, and pre-effect diagnostics."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_auto import server
from spsheet_core import outcome
from spsheet_get import cell_exports
from spsheet_get import cli as read_cli
from spsheet_get import gas as share
from spsheet_write import cli as write_cli
from spsheet_write import gas
from spsheet_write.changes import (
    ChangePlan,
    ReviewError,
    approval_groups,
    compile_changes,
    default_choices,
    destructive,
    omit_unchanged,
)
from test_changes import op, plan
from test_write import SID, metadata


def _cond(sheet="明細", **kwargs):
    return dict(op="conditional", sheet=sheet, **kwargs)


class FormattingAndRulesTest(unittest.TestCase):
    def test_format_null_resets_fields_via_field_mask(self):
        proposal = plan(
            op(
                "format",
                range="A1:B2",
                style={
                    "bold": None,
                    "italic": None,
                    "underline": None,
                    "strikethrough": None,
                    "fontFamily": None,
                    "fontSize": None,
                    "textColor": None,
                    "background": None,
                    "horizontalAlignment": None,
                    "verticalAlignment": None,
                    "wrap": None,
                    "number": None,
                    "borders": None,
                },
            )
        )
        req = compile_changes(proposal, metadata()).requests[0]["repeatCell"]
        self.assertEqual(req["cell"], {"userEnteredFormat": {}})
        self.assertEqual(
            set(req["fields"].split(",")),
            {
                "userEnteredFormat.textFormat.bold",
                "userEnteredFormat.textFormat.italic",
                "userEnteredFormat.textFormat.underline",
                "userEnteredFormat.textFormat.strikethrough",
                "userEnteredFormat.textFormat.fontFamily",
                "userEnteredFormat.textFormat.fontSize",
                "userEnteredFormat.textFormat.foregroundColorStyle",
                "userEnteredFormat.backgroundColorStyle",
                "userEnteredFormat.horizontalAlignment",
                "userEnteredFormat.verticalAlignment",
                "userEnteredFormat.wrapStrategy",
                "userEnteredFormat.numberFormat",
                "userEnteredFormat.borders",
            },
        )
        edge_reset = plan(op("format", range="A1", style={"borders": {"top": None, "bottom": {"style": "SOLID"}}}))
        edge_req = compile_changes(edge_reset, metadata()).requests[0]["repeatCell"]
        self.assertEqual(edge_req["cell"]["userEnteredFormat"]["borders"], {"bottom": {"style": "SOLID"}})
        self.assertEqual(edge_req["fields"], "userEnteredFormat.borders.top,userEnteredFormat.borders.bottom")
        for bad in ({"number": None, "pattern": "0.00"},):
            with self.assertRaises(ReviewError):
                plan(op("format", range="A1", style=bad))
        with self.assertRaises(ReviewError):
            plan(_cond(range="A1", formula="=A1>0", style={"bold": None}))

    def test_format_update_borders_outer_inner_and_scope(self):
        proposal = plan(
            op(
                "format",
                range="A1:C5",
                style={
                    "borders": {
                        "outer": {"style": "SOLID_MEDIUM", "color": "#112233"},
                        "inner": {"style": "DOTTED"},
                        "bottom": {"style": "DOUBLE"},
                    },
                },
            )
        )
        req = compile_changes(proposal, metadata()).requests[0]
        self.assertEqual(list(req), ["updateBorders"])
        body = req["updateBorders"]
        self.assertEqual(body["top"]["style"], "SOLID_MEDIUM")
        self.assertEqual(body["left"]["style"], "SOLID_MEDIUM")
        self.assertEqual(body["right"]["style"], "SOLID_MEDIUM")
        self.assertEqual(body["bottom"], {"style": "DOUBLE"})
        self.assertEqual(body["innerHorizontal"], {"style": "DOTTED"})
        self.assertEqual(body["innerVertical"], {"style": "DOTTED"})

        scoped = plan(
            op(
                "format",
                range="A1:C5",
                style={
                    "borders": {"scope": "range", "top": {"style": "SOLID"}, "bottom": None},
                },
            )
        )
        sbody = compile_changes(scoped, metadata()).requests[0]["updateBorders"]
        self.assertEqual(set(sbody), {"range", "top", "bottom"})
        self.assertEqual(sbody["bottom"], {"style": "NONE"})

        # Mixing range borders with other cell style attributes must be split.
        with self.assertRaisesRegex(ReviewError, "別の format 操作"):
            plan(op("format", range="A1:C5", style={"bold": True, "borders": {"outer": {"style": "SOLID"}}}))
        # Empty range border spec and null scope are rejected.
        with self.assertRaises(ReviewError):
            plan(op("format", range="A1:C5", style={"borders": {"scope": "range"}}))
        with self.assertRaises(ReviewError):
            plan(op("format", range="A1:C5", style={"borders": {"scope": None, "top": {"style": "SOLID"}}}))

    def test_validation_boolean_one_of_range_clear_and_filtered_rows(self):
        b_req = compile_changes(
            plan(op("validation", range="D2:D10", type="BOOLEAN", filteredRowsIncluded=True)),
            metadata(),
        ).requests[0]["setDataValidation"]
        self.assertEqual(b_req["rule"]["condition"], {"type": "BOOLEAN"})
        self.assertTrue(b_req["filteredRowsIncluded"])

        r_batch = compile_changes(
            plan(
                op("validation", range="C2:C10", type="ONE_OF_RANGE", source="=明細!A2:A20", filteredRowsIncluded=False)
            ),
            metadata(),
        )
        self.assertTrue(r_batch.formulas)
        r_req = r_batch.requests[0]["setDataValidation"]
        self.assertEqual(
            r_req["rule"]["condition"], {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "=明細!A2:A20"}]}
        )
        self.assertFalse(r_req["filteredRowsIncluded"])

        c_req = compile_changes(
            plan(op("validation", range="C2:C10", clear=True, filteredRowsIncluded=True)),
            metadata(),
        ).requests[0]["setDataValidation"]
        self.assertNotIn("rule", c_req)
        self.assertTrue(c_req["filteredRowsIncluded"])

        for bad in (
            op("validation", range="C2:C10", type="BOOLEAN", choices=["a"]),
            op("validation", range="C2:C10", type="ONE_OF_RANGE", source="A2:A10"),
            op("validation", range="C2:C10", clear=False),
            op("validation", range="C2:C10", clear=True, choices=["a"]),
            op("validation", range="C2:C10", choices=["a"], filteredRowsIncluded="yes"),
            op("validation", range="C2:C10"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                plan(bad)

    def test_conditional_update_delete_and_index_shift_prevention(self):
        meta = metadata()
        rule_range = {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 10, "startColumnIndex": 0, "endColumnIndex": 1}
        meta["sheets"][0]["conditionalFormats"] = [{"ranges": [rule_range]} for _ in range(4)]

        ok_plan = plan(
            _cond(range="A1:A10", action="update", index=2, formula="=A1>5", style={"bold": True}),
            _cond(range="A1:A10", action="delete", index=3),
            _cond(range="A1:A10", action="delete", index=1),
            _cond(range="A1:A10", action="update", index=0, formula="=A1<0", style={"italic": True}),
        )
        batch = compile_changes(ok_plan, meta)
        self.assertEqual(
            [next(iter(r)) for r in batch.requests],
            [
                "updateConditionalFormatRule",
                "deleteConditionalFormatRule",
                "deleteConditionalFormatRule",
                "updateConditionalFormatRule",
            ],
        )
        self.assertEqual(batch.requests[1]["deleteConditionalFormatRule"], {"sheetId": 0, "index": 3})

        # A rule open to the end of the tab covers the same cells as the range that ends there, and stays open.
        rows = meta["sheets"][0]["properties"]["gridProperties"]["rowCount"]
        whole = {"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 2, "endColumnIndex": 3}
        opened = metadata() | {"sheets": [metadata()["sheets"][0] | {"conditionalFormats": [{"ranges": [whole]}]}]}
        change = dict(index=0, formula="=C2>5", style={"bold": True})
        batch = compile_changes(plan(_cond(range=f"C2:C{rows}", action="update", **change)), opened)
        self.assertEqual(batch.requests[0]["updateConditionalFormatRule"]["rule"]["ranges"], [whole])
        with self.assertRaises(ReviewError):
            compile_changes(plan(_cond(range=f"C2:C{rows - 1}", action="update", **change)), opened)

        # Out-of-range index against live metadata fails with target_changed.
        with self.assertRaises(ReviewError) as exc:
            compile_changes(plan(_cond(range="A1", action="delete", index=4)), meta)
        self.assertEqual(exc.exception.reason, "target_changed")

        # Shift hazards on the same sheet must be rejected.
        for bad in (
            (_cond(range="A1", action="delete", index=1), _cond(range="A1", action="delete", index=3)),
            (
                _cond(range="A1", action="delete", index=1),
                _cond(range="A1", action="update", index=2, formula="=A1>1", style={"bold": True}),
            ),
            (
                _cond(range="A1", action="update", index=1, formula="=A1>1", style={"bold": True}),
                _cond(range="A1", action="delete", index=1),
            ),
            (_cond(range="A1", formula="=A1>1", style={"bold": True}), _cond(range="A1", action="delete", index=0)),
            (
                _cond(range="A1", action="update", index=0, formula="=A1>1", style={"bold": True}),
                _cond(range="A1", formula="=A1>2", style={"bold": True}),
            ),
            (_cond(range="A1", action="delete", index=0, formula="=A1>1"),),
            (_cond(range="A1", action="delete", index=-1),),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                plan(*bad)

        # Separate sheets do not collide on conditional format indices.
        two_sheets = ChangePlan(
            SID,
            "別タブ",
            {"明細": 0, "集計": 1},
            [
                _cond("明細", range="A1", action="delete", index=0),
                _cond("集計", range="A1", action="delete", index=2),
            ],
        )
        self.assertEqual(len(compile_changes(two_sheets).requests), 2)

    def test_validation_generic_condition_types(self):
        cases = (
            (
                op("validation", range="C2:C5", type="NUMBER_GREATER", values=["0"]),
                {"type": "NUMBER_GREATER", "values": [{"userEnteredValue": "0"}]},
                False,
            ),
            (
                op("validation", range="C2:C5", type="NUMBER_BETWEEN", values=["1", "10"]),
                {"type": "NUMBER_BETWEEN", "values": [{"userEnteredValue": "1"}, {"userEnteredValue": "10"}]},
                False,
            ),
            (
                op("validation", range="C2:C5", type="DATE_AFTER", values=[{"relativeDate": "TODAY"}]),
                {"type": "DATE_AFTER", "values": [{"relativeDate": "TODAY"}]},
                False,
            ),
            (
                op("validation", range="C2:C5", type="TEXT_CONTAINS", values=["完了"]),
                {"type": "TEXT_CONTAINS", "values": [{"userEnteredValue": "完了"}]},
                False,
            ),
            (op("validation", range="C2:C5", type="BLANK"), {"type": "BLANK"}, False),
            (
                op("validation", range="C2:C5", type="ONE_OF_LIST", values=["未処理", "完了"]),
                {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "未処理"}, {"userEnteredValue": "完了"}]},
                False,
            ),
            (
                op("validation", range="C2:C5", type="CUSTOM_FORMULA", values=["=C2>0"]),
                {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=C2>0"}]},
                True,
            ),
            (
                op("validation", range="C2:C5", type="NUMBER_LESS_THAN_EQ", values=[10]),
                {"type": "NUMBER_LESS_THAN_EQ", "values": [{"userEnteredValue": "10"}]},
                False,
            ),
        )
        for change, expected, formulas in cases:
            with self.subTest(change=change):
                batch = compile_changes(plan(change), metadata())
                rule = batch.requests[0]["setDataValidation"]["rule"]
                self.assertEqual(rule["condition"], expected)
                self.assertEqual(batch.formulas, formulas)
                self.assertIn("条件値", batch.lines[0]) if "values" in change else None

        for bad in (
            op("validation", range="C2:C5", type="NUMBER_GREATER"),
            op("validation", range="C2:C5", type="NUMBER_BETWEEN", values=["1"]),
            op("validation", range="C2:C5", type="NUMBER_GREATER", values=["abc"]),
            op("validation", range="C2:C5", type="TEXT_IS_URL", values=["x"]),
            op("validation", range="C2:C5", type="FILTER_EXPRESSION", values=["x"]),
            op("validation", range="C2:C5", type="NO_SUCH_TYPE", values=["x"]),
            op("validation", range="C2:C5", type="BOOLEAN", values=["x"]),
            op("validation", range="C2:C5", type="NUMBER_EQ", values=[{"relativeDate": "TODAY"}]),
            op("validation", range="C2:C5", type="ONE_OF_LIST", choices=["a"], values=["b"]),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                plan(bad)

    def test_conditional_condition_types_and_gradient(self):
        batch = compile_changes(
            plan(_cond(range="A1:A10", type="NUMBER_EQ", values=["0"], style={"background": "#ff0000"})), metadata()
        )
        rule = batch.requests[0]["addConditionalFormatRule"]["rule"]
        self.assertEqual(rule["booleanRule"]["condition"], {"type": "NUMBER_EQ", "values": [{"userEnteredValue": "0"}]})
        self.assertFalse(batch.formulas)

        batch = compile_changes(
            plan(
                _cond(
                    range="A1:A10",
                    type="DATE_NOT_BETWEEN",
                    values=["2026-01-01", {"relativeDate": "TOMORROW"}],
                    style={"bold": True},
                )
            ),
            metadata(),
        )
        self.assertEqual(
            batch.requests[0]["addConditionalFormatRule"]["rule"]["booleanRule"]["condition"]["values"],
            [{"userEnteredValue": "2026-01-01"}, {"relativeDate": "TOMORROW"}],
        )

        gradient_spec = {
            "minpoint": {"type": "NUMBER", "value": "0", "color": "#f8696b"},
            "midpoint": {"type": "PERCENT", "value": "50", "color": "#ffeb84"},
            "maxpoint": {"type": "NUMBER", "value": 100, "color": "#63be7b"},
        }
        batch = compile_changes(plan(_cond(range="A1:A10", gradient=gradient_spec)), metadata())
        rule = batch.requests[0]["addConditionalFormatRule"]["rule"]
        self.assertNotIn("booleanRule", rule)
        points = rule["gradientRule"]
        self.assertEqual(points["minpoint"]["value"], "0")
        self.assertEqual(points["maxpoint"]["value"], "100")
        self.assertEqual(points["midpoint"]["type"], "PERCENT")
        self.assertEqual(
            points["minpoint"]["color"], {"rgbColor": {"red": 248 / 255, "green": 105 / 255, "blue": 107 / 255}}
        )
        self.assertIn("グラデーション", batch.lines[0])
        self.assertIn("#f8696b", batch.lines[0])
        self.assertNotIn("minpoint", batch.lines[0])

        meta = metadata()
        meta["sheets"][0]["conditionalFormats"] = [
            {
                "ranges": [
                    {"sheetId": 0, "startRowIndex": 0, "endRowIndex": 10, "startColumnIndex": 0, "endColumnIndex": 1}
                ],
                "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=A1>0"}]}},
            }
        ]
        batch = compile_changes(plan(_cond(range="A1:A10", action="update", index=0, gradient=gradient_spec)), meta)
        self.assertIn("gradientRule", batch.requests[0]["updateConditionalFormatRule"]["rule"])

        ends = {"minpoint": {"type": "MIN", "color": "#ffffff"}, "maxpoint": {"type": "MAX", "color": "#000000"}}
        points = compile_changes(plan(_cond(range="A1:A10", gradient=ends)), metadata()).requests[0][
            "addConditionalFormatRule"
        ]["rule"]["gradientRule"]
        self.assertEqual((points["minpoint"]["type"], points["maxpoint"]["type"]), ("MIN", "MAX"))
        self.assertNotIn("value", points["maxpoint"])

        for bad in (
            _cond(range="A1", type="NUMBER_BETWEEN", values=["1"], style={"bold": True}),
            _cond(range="A1", type="NUMBER_EQ", values=["0"], formula="=A1>0", style={"bold": True}),
            _cond(range="A1", type="NUMBER_EQ", values=["0"]),
            _cond(range="A1", gradient=gradient_spec, style={"bold": True}),
            _cond(range="A1", gradient={"minpoint": {"type": "MIN", "color": "#000000"}}),
            _cond(
                range="A1",
                gradient={
                    "minpoint": {"type": "MIN", "value": "0", "color": "#000000"},
                    "maxpoint": {"type": "MAX", "color": "#ffffff"},
                },
            ),
            _cond(
                range="A1",
                gradient={
                    "minpoint": {"type": "NUMBER", "value": "0"},
                    "maxpoint": {"type": "NUMBER", "value": "1", "color": "#ffffff"},
                },
            ),
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                plan(bad)

    def test_date_conditions_accept_typed_dates_and_refuse_impossible_ones(self):
        from spsheet_write.formatting import condition

        for value in (
            "2026-12-22",
            "2026/2/1 13:30",
            "12/31/2026",
            "31/12/2026",
            "26/12/22",
            "2/29",
            "2024.02.29",
            "2026年12月22日（火）",
            "令和8年12月22日",
            "December 22, 2026",
            "Tue, 22 Dec 2026",
            "22-Dec-26",
            "12月22日",
            "=TODAY()",
        ):
            with self.subTest(value=value):
                condition("DATE_EQ", [value])
        for value in (
            "2026-02-30",
            "2025/2/29",
            "13/13/2026",
            "来週",
            "abc",
            "46000",
            "1.5",
            "Foo 3, 2026",
            "+TODAY()",
            "=",
        ):
            with self.subTest(value=value), self.assertRaises(ReviewError):
                condition("DATE_EQ", [value])

    def test_number_conditions_share_the_cell_value_limit(self):
        from spsheet_write.formatting import condition, gradient

        limit = 2**53 - 1
        for value in (limit, -limit, str(limit), "50%"):
            with self.subTest(value=value):
                condition("NUMBER_EQ", [value])
        for value in (limit + 1, -limit - 1, str(limit + 2), 1e300, "nan", "inf", float("nan"), "1_0"):
            with self.subTest(value=value), self.assertRaises(ReviewError):
                condition("NUMBER_EQ", [value])
        with self.assertRaises(ReviewError):
            gradient(
                {
                    "minpoint": {"type": "NUMBER", "value": limit + 1, "color": "#ffffff"},
                    "maxpoint": {"type": "MAX", "color": "#000000"},
                }
            )

    def test_omit_unchanged_keeps_formula_flags_from_condition_values(self):
        cases = (
            (op("validation", range="C2:C5", type="CUSTOM_FORMULA", values=["=C2>0"]), True),
            (op("validation", range="C2:C5", type="DATE_AFTER", values=["=TODAY()"]), True),
            (_cond(range="A1", type="CUSTOM_FORMULA", values=["=A1>0"], style={"bold": True}), True),
            (_cond(range="A1", type="DATE_EQ", values=["=TODAY()"], style={"bold": True}), True),
            (op("validation", range="C2:C5", type="ONE_OF_RANGE", source="=明細!A2:A20"), True),
            (_cond(range="A1", formula="=A1>0", style={"bold": True}), True),
            (op("validation", range="C2:C5", type="NUMBER_GREATER", values=["0"]), False),
            (_cond(range="A1", type="NUMBER_EQ", values=["0"], style={"bold": True}), False),
        )
        for change, formulas in cases:
            with self.subTest(change=change):
                proposal = plan(change)
                batch = compile_changes(proposal, metadata())
                self.assertEqual(batch.formulas, formulas)
                omit_unchanged(proposal, batch, {})
                self.assertEqual(batch.formulas, formulas)

        # On a newly added tab the same loss would let policy approval apply
        # a formula-bearing validation without the formula warning.
        proposal = plan(
            op("add", "入力", rows=100, cols=10),
            op("validation", "入力", range="C2:C5", type="CUSTOM_FORMULA", values=["=C2>0"]),
        )
        batch = compile_changes(proposal, metadata())
        omit_unchanged(proposal, batch, {})
        self.assertTrue(batch.formulas)

    def test_text_runs_all_empty_format_is_a_destructive_clear(self):
        from spsheet_write import engine

        for runs in (
            [],
            [{"startIndex": 0, "style": {}}],
            [{"startIndex": 0, "style": {"bold": None}}],
            [{"startIndex": 0, "style": {"bold": None, "italic": None}}, {"startIndex": 2, "style": {}}],
        ):
            with self.subTest(runs=runs):
                proposal = plan(op("textFormatRuns", range="A1", runs=runs))
                item = proposal.changes[0]
                self.assertTrue(destructive(item))
                self.assertTrue(destructive(item, proposal.tabs))
                self.assertEqual(default_choices(proposal, approval_groups(proposal)), [False])
                self.assertIn("delete", engine.classify(proposal, set())[0])
                batch = compile_changes(proposal, metadata())
                self.assertIn("すべて解除", batch.lines[0])
                self.assertTrue(any("すべて解除" in line for line in batch.deletions))
                update = batch.requests[0]["updateCells"]
                self.assertEqual(update["rows"][0]["values"][0], {"textFormatRuns": []})

        # An empty segment beside a real format is a partial clear of that
        # segment only, not a whole-cell clear.
        proposal = plan(
            op(
                "textFormatRuns",
                range="A1",
                runs=[{"startIndex": 0, "style": {"bold": True}}, {"startIndex": 2, "style": {}}],
            )
        )
        self.assertFalse(destructive(proposal.changes[0], proposal.tabs))
        self.assertNotIn("delete", engine.classify(proposal, set())[0])
        update = compile_changes(proposal, metadata()).requests[0]["updateCells"]
        self.assertEqual(
            update["rows"][0]["values"][0]["textFormatRuns"],
            [{"startIndex": 0, "format": {"bold": True}}, {"startIndex": 2, "format": {}}],
        )


class RemoteGasAndDiagnosticsTest(OfflineProject):
    project_name = "合成案件"

    def _run_json(self, fn, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = fn(argv)
        data = json.loads(out.getvalue().strip())
        return code, data, err.getvalue()

    def test_gas_remote_home_plan_with_explicit_manifest_and_receiver_verification(self):
        bound = "1BoundSheetIdAbCdEfGhIjKlMnOpQrStUvWxYz012"
        drop = share.ensure_folder(self.project, bound, "合成ブック")
        (drop / "gas" / "Util.gs").write_text("function util() {\n  return 1;\n}\n", encoding="utf-8", newline="\n")

        def auto_share():
            def review(project, sid, pseudonyms, full_books=None, **_):
                return share.prepare(project, sid, "limited", pseudonyms, full_books)

            with patch.object(share, "review", side_effect=review):
                self.assertEqual(read_cli.main(["request", "gas", "--project", self.project.name, "--id", bound]), 0)
            names = cell_exports.project_pseudonyms(self.project)
            shared = share.verify(self.project, bound, names)
            digest = hashlib.sha256((shared / "manifest.json").read_bytes()).hexdigest()
            return names.spreadsheet(bound)[1:-1], shared, digest

        label, _shared1, digest1 = auto_share()
        draft = self.project / "changes" / "gas-draft.json"
        plan_out = "gas-remote.plan.json"

        # Simulate sender running in a separate home (no private DB or drop folder) with receiver enabled.
        with tempfile.TemporaryDirectory() as sender_home:
            from spsheet_core import access, receiver

            with (
                patch.object(access, "home", return_value=Path(sender_home)),
                patch.object(receiver, "enabled", return_value=True),
            ):
                # Missing manifest in receiver mode -> structured write_arguments_invalid.
                draft.write_text(
                    json.dumps(
                        {
                            "gas": label,
                            "purpose": "別ホームテスト",
                            "edits": [{"file": "Util.gs", "old": "return 1;", "new": "return 2;"}],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                code, data, _ = self._run_json(
                    write_cli.main,
                    [
                        "plan",
                        "--project",
                        self.project.name,
                        "--changes",
                        draft.name,
                        "-o",
                        plan_out,
                        "--result-format=json",
                    ],
                )
                self.assertEqual(code, 2)
                self.assertEqual(
                    (data["status"], data["reason"], data["stage"], data["safe_next"]),
                    ("invalid", "write_arguments_invalid", "prepare", "correct_arguments"),
                )
                self.assertIn("manifest", data["hint"])

                # Explicit manifest succeeds without accessing private DB.
                draft.write_text(
                    json.dumps(
                        {
                            "gas": label,
                            "purpose": "別ホームテスト",
                            "manifest": digest1,
                            "edits": [{"file": "Util.gs", "old": "return 1;", "new": "return 2;"}],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                code, data, _ = self._run_json(
                    write_cli.main,
                    [
                        "plan",
                        "--project",
                        self.project.name,
                        "--changes",
                        draft.name,
                        "-o",
                        plan_out,
                        "--result-format=json",
                    ],
                )
                self.assertEqual(code, 0, data)
                self.assertEqual(data["status"], "proposal_saved")

                self.assertEqual(list(Path(sender_home).iterdir()), [])

        saved = json.loads((self.project / "changes" / plan_out).read_text(encoding="utf-8"))
        with patch.object(gas, "review", side_effect=lambda change, export, fail: export(change.compose({1}), 1)):
            code, body = server.dispatch(
                {
                    "schema": outcome.SCHEMA,
                    "request_ref": "R-" + "c" * 32,
                    "payload": {"write": saved, "review": True, "project": self.project.name, "file": None},
                }
            )
        self.assertEqual((code, json.loads(body)["status"]), (0, "gas_candidate_exported"))
        self.assertIn("return 1;", (drop / "gas" / "Util.gs").read_text(encoding="utf-8"))

        # Receiver side: empty manifest rejected before attempt claim.
        ref = "R-" + "a" * 32
        empty_payload = {
            "write": {
                "gas": label,
                "purpose": "空manifest",
                "manifest": "",
                "edits": [{"file": "Util.gs", "old": "return 1;", "new": "return 2;"}],
            },
            "review": True,
            "project": self.project.name,
            "file": None,
        }
        code, body = server.dispatch({"schema": outcome.SCHEMA, "request_ref": ref, "payload": empty_payload})
        self.assertEqual(code, 2)
        parsed = json.loads(body)
        self.assertEqual(
            (parsed["status"], parsed["reason"], parsed["stage"]), ("invalid", "request_invalid", "admission")
        )

        # Receiver side: after republication, old manifest still in sources/ is rejected as gas_plan_stale.
        _label2, _shared2, _digest2 = auto_share()
        stale_plan = json.loads((self.project / "changes" / plan_out).read_text(encoding="utf-8"))
        stale_plan["edits"][0]["new"] = "return 3;"
        code, body = server.dispatch(
            {
                "schema": outcome.SCHEMA,
                "request_ref": "R-" + "b" * 32,
                "payload": {"write": stale_plan, "review": True, "project": self.project.name, "file": None},
            }
        )
        self.assertEqual(code, 1)
        parsed = json.loads(body)
        self.assertEqual(
            (parsed["status"], parsed["reason"], parsed["stage"]), ("rejected", "gas_plan_stale", "prepare")
        )

    def test_read_pre_effect_diagnostics_and_no_canary_leak(self):
        canary = "SECRET_CANARY_9999"
        code, data, err = self._run_json(read_cli.main, ["request", "unknown_kind", "--result-format=json"])
        self.assertEqual(code, 2)
        self.assertEqual(
            (data["status"], data["reason"], data["stage"], data["safe_next"]),
            ("invalid", "read_arguments_invalid", "prepare", "correct_arguments"),
        )
        self.assertIn("structure", data["hint"])

        code, data, err = self._run_json(
            read_cli.main,
            [
                "request",
                "header",
                "--project",
                self.project.name,
                "--id",
                SID,
                "--suggest",
                f"{canary}!A1:B2",
                "--result-format=json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(
            (data["status"], data["reason"], data["stage"], data["safe_next"]),
            ("invalid", "read_arguments_invalid", "prepare", "correct_arguments"),
        )
        self.assertNotIn(canary, json.dumps(data, ensure_ascii=False))
        self.assertNotIn(canary, err)

    def test_write_plan_pre_effect_diagnostics_and_safe_locations(self):
        canary = "PRIVATE_VALUE_CANARY_777"
        # Missing -o/--output
        code, data, _ = self._run_json(
            write_cli.main,
            ["plan", "--project", self.project.name, "--changes", "missing.json", "--result-format=json"],
        )
        self.assertEqual(code, 2)
        self.assertEqual(
            (data["status"], data["reason"], data["stage"], data["safe_next"]),
            ("invalid", "write_arguments_invalid", "prepare", "correct_arguments"),
        )
        self.assertIn("-o/--output", data["hint"])

        # Missing draft file
        code, data, _ = self._run_json(
            write_cli.main,
            [
                "plan",
                "--project",
                self.project.name,
                "--changes",
                "missing.json",
                "-o",
                "out.plan.json",
                "--result-format=json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(
            (data["status"], data["reason"], data["stage"], data["safe_next"]),
            ("invalid", "write_arguments_invalid", "prepare", "correct_arguments"),
        )
        self.assertIn("見つかりません", data["hint"])

        # Draft error at 2nd operation preserves safe location without leaking canary.
        draft = self.project / "changes" / "bad-draft.json"
        draft.write_text(
            json.dumps(
                {
                    "spreadsheet_id": SID,
                    "purpose": "診断テスト",
                    "tabs": {canary: 0},
                    "changes": [
                        {"op": "write", "sheet": canary, "range": "A1", "values": [[canary]]},
                        {"op": "format", "sheet": canary, "range": "BAD_RANGE", "style": {"bold": True}},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        code, data, err = self._run_json(
            write_cli.main,
            [
                "plan",
                "--project",
                self.project.name,
                "--changes",
                draft.name,
                "-o",
                "bad.plan.json",
                "--result-format=json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(
            (data["status"], data["reason"], data["stage"], data["safe_next"]),
            ("invalid", "write_arguments_invalid", "prepare", "correct_arguments"),
        )
        self.assertIn("変更 2：", data["hint"])
        self.assertIn("A1:C5", data["hint"])
        self.assertNotIn(canary, json.dumps(data, ensure_ascii=False))
        self.assertNotIn(canary, err)

        # Existing output path -> write_arguments_invalid before any send.
        good = self.project / "changes" / "good-draft.json"
        good.write_text(
            json.dumps(
                {
                    "spreadsheet_id": SID,
                    "purpose": "正常",
                    "tabs": {"明細": 0},
                    "changes": [{"op": "format", "sheet": "明細", "range": "A1", "style": {"bold": True}}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        code, data, _ = self._run_json(
            write_cli.main,
            [
                "plan",
                "--project",
                self.project.name,
                "--changes",
                good.name,
                "-o",
                "dup.plan.json",
                "--result-format=json",
            ],
        )
        self.assertEqual(code, 0)
        self.assertEqual(data["status"], "proposal_saved")
        code, data, _ = self._run_json(
            write_cli.main,
            [
                "plan",
                "--project",
                self.project.name,
                "--changes",
                good.name,
                "-o",
                "dup.plan.json",
                "--result-format=json",
            ],
        )
        self.assertEqual(code, 2)
        self.assertEqual(
            (data["status"], data["reason"], data["stage"], data["safe_next"]),
            ("invalid", "write_arguments_invalid", "prepare", "correct_arguments"),
        )
        self.assertIn("同名のファイル", data["hint"])
