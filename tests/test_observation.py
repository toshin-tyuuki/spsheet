"""Synthetic approval across the public proposal, ticket and actual send boundary."""

from unittest.mock import Mock, patch

from offline import OfflineProject
from spsheet_get import execution
from spsheet_write import cli, engine
from spsheet_write.changes import ChangePlan, ReviewError, selected_plan
from test_changes import op, plan
from test_write import SID, metadata


class Observation(OfflineProject):
    def setUp(self):
        super().setUp()
        self.http = Mock()
        self.http.fetch_sheet_metadata.side_effect = self.fetch
        self.cells = {}
        self.rules = []
        self.required = "effectiveValue"

    def fetch(self, book, *, params):
        self.assertEqual(book, SID)
        result = metadata()
        sheet = result["sheets"][0]
        if "conditionalFormats" in params["fields"]:
            sheet["conditionalFormats"] = list(self.rules)
        if "ranges" in params:
            self.assertIn(self.required, params["fields"])
            sheet["data"] = []
            for address in params["ranges"]:
                self.assertTrue(address.startswith("'明細'!"))
                a1 = address.split("!")[1]
                self.assertIn(a1, ("A2", "B2"))
                sheet["data"].append(
                    {"startRow": 1, "startColumn": int(a1 == "B2"), "rowData": [{"values": [self.cells.get(a1, {})]}]}
                )
        return result

    def test_alias_and_checks_do_not_transfer_approval_or_repeat_an_unknown_send(self):
        named = plan(op("write", range="B2", values=[[81]]))
        by_id = ChangePlan(SID, "採点", {"sheet_id:0": 0}, [op("write", "sheet_id:0", range="B2", values=[[81]])])
        guarded = ChangePlan(SID, "採点", by_id.tabs, by_id.changes, [{"sheet": "sheet_id:0", "range": "A2"}])
        reviewed = cli.target(self.http, by_id)
        for changed in (named, guarded):
            self.assertEqual(engine.fingerprint(by_id), engine.fingerprint(changed))
            with self.assertRaises(ReviewError):
                cli.apply_once(self.http, changed, reviewed)
        self.http.batch_update.assert_not_called()
        store = engine.Store(self.project / "synthetic.sqlite")
        self.addCleanup(store.db.close)

        def confirm(proposal, http, *, session, project):
            session.applied(
                cli.apply_once(
                    http,
                    proposal,
                    cli.target(http, proposal),
                    on_approval=session.on_approval,
                    before_send=session.before_send,
                )
            )

        self.enterContext(patch.object(cli, "review", confirm))
        self.http.batch_update.side_effect = TimeoutError()
        connect = lambda: self.http
        self.assertEqual(engine.process(store, named, connect).status, "unknown")
        self.assertEqual(engine.process(store, guarded, connect).status, "duplicate")
        self.assertEqual(engine.process(store, by_id, connect, retry=True).status, "duplicate")
        self.http.batch_update.assert_called_once()

    def test_id_only_shared_key_and_subset_bound_to_original(self):
        old = "private-canary"
        self.cells["A2"] = {"userEnteredValue": {"stringValue": old}}
        payload = {
            "format_version": 2,
            "spreadsheet_id": SID,
            "pseudonymized": False,
            "observed_period": {"start_utc": "2026-12-16T00:00:00Z", "end_utc": "2026-12-16T00:00:01Z"},
            "cells": [
                {
                    "sheet": "タブ1",
                    "sheet_id": 0,
                    "cell": "A2",
                    "source": "input",
                    "display_value": old,
                    "value": old,
                    "value_type": "string",
                }
            ],
        }
        from spsheet_get import cli as reader

        with patch.object(execution, "_review_cells", return_value={"ok": True, "release": (payload, "key.json")}):
            reader.main(
                [
                    "request",
                    "cells",
                    "--id",
                    SID,
                    "--project",
                    "demo",
                    "--suggest",
                    "sheet_id:0!A2",
                    "--result-format=json",
                ]
            )
        published = self.result("artifact_released")["public_artifact_ref"]
        with patch.object(cli.google, "reader", side_effect=AssertionError("unexpected Google read")):
            reader.main(
                ["request", "cells", "--id", SID, "--project", "demo", "--verify", "key.json", "--result-format=json"]
            )
        ref = self.result("verified")["public_artifact_ref"]
        self.assertEqual(ref, published)
        proposal = ChangePlan(
            SID,
            "採点",
            {"sheet_id:0": 0},
            [op("add", "別", rows=5, cols=1), op("write", "sheet_id:0", range="B2", values=[[81]])],
            [{"sheet": "sheet_id:0", "range": "A2", "artifact": ref}],
        )
        proposal.save(self.project / "changes/draft.json")
        store = self.history(engine.Store)
        chosen = selected_plan(proposal, cli.approval_groups(proposal), [False, True])
        reviewed = cli.target(self.http, chosen)
        self.assertTrue(any(old in row.text for row in reviewed.ticket.render_model))
        self.cells["A2"] = {"userEnteredValue": {"stringValue": "別人"}}
        with self.assertRaises(ReviewError):
            cli.apply_once(self.http, chosen, reviewed)
        with self.assertRaises(ReviewError):
            cli.target(self.http, chosen)
        self.http.batch_update.assert_not_called()
        self.cells["A2"] = {"userEnteredValue": {"stringValue": old}}

        def confirm(proposal, http, *, session, project):
            selected = selected_plan(proposal, cli.approval_groups(proposal), [False, True])
            session.applied(
                cli.apply_once(
                    http,
                    selected,
                    cli.target(http, selected),
                    on_approval=session.on_approval,
                    before_send=session.before_send,
                )
            )

        with patch.object(cli.google, "writer", return_value=self.http), patch.object(cli, "review", confirm):
            cli.main(
                [
                    "plan",
                    "--changes",
                    "draft.json",
                    "--project",
                    "demo",
                    "-o",
                    "plan.json",
                    "--send-for-review",
                    "--result-format=json",
                ]
            )
        result = self.result("applied_subset", "明細")
        self.assertEqual(result["applied_ops"], [2])
        self.http.batch_update.assert_called_once()
        (request,) = self.http.batch_update.call_args.args[1]["requests"]
        self.assertEqual(request["updateCells"]["range"]["startColumnIndex"], 1)
        from spsheet_auto.dashboard_data import attempt_notes

        note = attempt_notes(store, store.find_attempt(result["request_ref"])[0])
        self.assertIn("2", note)

    def test_settings_and_sort_are_observed_and_bound(self):
        for change, key, before in (
            (op("format", range="B2", style={"bold": True}), "userEnteredFormat", {"textFormat": {"bold": False}}),
            (op("validation", range="B2", choices=["a"]), "dataValidation", {"strict": True}),
            (op("sort", range="B2", column="B", order="ASCENDING"), "effectiveValue", {"numberValue": 0}),
        ):
            with self.subTest(key=key):
                self.required = key
                self.cells["B2"] = {key: before}
                proposal = plan(change)
                self.assertTrue(engine.classify(proposal, {(0, "明細")})[1])
                reviewed = cli.target(self.http, proposal)
                self.assertTrue(any(next(iter(before)) in r.text for r in reviewed.ticket.render_model))
                text = "\n".join(r.text for r in reviewed.ticket.render_model)
                if key == "userEnteredFormat":
                    self.assertIn('変更を指定した書式　指定の項目を反映 {"textFormat": {"bold": true}}', text)
                    self.assertIn("B2　太字 false → true", text)
                elif key == "dataValidation":
                    self.assertIn('B2　{"strict": true} → ', text)
                    self.assertIn('"userEnteredValue": "a"', text)
                self.cells.clear()
                with self.assertRaises(ReviewError) as stopped:
                    cli.apply_once(self.http, proposal, reviewed)
                self.assertEqual(stopped.exception.reason, "observation_changed")
        proposal = plan(op("conditional", range="B2", formula="=TRUE", style={"bold": True}))
        reviewed = cli.target(self.http, proposal)
        self.rules.append({"ranges": [{"sheetId": 0}]})
        with self.assertRaises(ReviewError):
            cli.apply_once(self.http, proposal, reviewed)
        self.http.batch_update.assert_not_called()

    def test_recalculation_alone_does_not_stop_a_send_but_a_new_formula_does(self):
        def seen(formula, value):
            return {"userEnteredValue": {"formulaValue": formula}, "effectiveValue": {"numberValue": value}}

        write = op("write", range="B2", values=[[81]])
        for checked, after, sent in (
            (False, seen("=NOW()", 2), True),
            (False, seen("=TODAY()", 1), False),
            (True, seen("=NOW()", 2), False),  # a check-only range compares the result itself
        ):
            with self.subTest(checked=checked, after=after):
                self.http.batch_update.reset_mock()
                self.cells["B2"] = seen("=NOW()", 1)
                checks = [{"sheet": "明細", "range": "B2"}] if checked else []
                proposal = ChangePlan(SID, "採点", {"明細": 0}, [write], checks)
                reviewed = cli.target(self.http, proposal)
                self.cells["B2"] = after
                if sent:
                    cli.apply_once(self.http, proposal, reviewed)
                else:
                    with self.assertRaises(ReviewError) as stopped:
                        cli.apply_once(self.http, proposal, reviewed)
                    self.assertEqual(stopped.exception.reason, "observation_changed")
                self.assertEqual(self.http.batch_update.called, sent)

    def test_offline_preview_cannot_collect_feedback(self):
        import tkinter as tk

        from tk_support import tk_root

        tk_root().destroy()
        with patch.object(tk.Tk, "mainloop", return_value=None), patch("spsheet_core.feedback.Feedback") as feedback:
            cli.review(plan(op("write", range="A1", values=[[1]])))
        feedback.assert_not_called()

    def test_native_review_shows_direct_format_before_and_after(self):
        from tk_support import tk_root, widgets

        tk_root().destroy()
        import tkinter as tk

        self.required = "userEnteredFormat"
        self.cells["B2"] = {"userEnteredFormat": {"textFormat": {"fontFamily": "OldFont"}}}
        proposal = plan(op("format", range="B2", style={"fontFamily": "NewFont"}))
        shown = []

        def inspect(root):
            root.update_idletasks()
            shown.extend(w.get("1.0", "end") for w in widgets(root) if isinstance(w, tk.Text))

        with patch.object(tk.Tk, "mainloop", inspect):
            cli.review(proposal, self.http)
        self.assertTrue(any("OldFont" in text and "NewFont" in text for text in shown))
        self.http.batch_update.assert_not_called()

    def test_calculated_zero_empty_string_and_error_are_not_blank(self):
        for value in ({"numberValue": 0}, {"stringValue": ""}, {"errorValue": {"type": "REF"}}):
            self.cells["B2"] = {"effectiveValue": value}
            for new in (None, 81):
                with self.assertRaises(ReviewError) as stopped:
                    cli.target(self.http, plan(op("write", range="B2", values=[[new]])))
                self.assertEqual(stopped.exception.reason, "manual_review_required")
        self.http.batch_update.assert_not_called()

    def test_format_diff_lists_only_changed_masked_items(self):
        from spsheet_write.changes import format_diff

        # Sheets omits zero color channels; the same red must not appear as a change.
        before = {"backgroundColorStyle": {"rgbColor": {"red": 1}}, "textFormat": {"italic": True}}
        after = {
            "backgroundColorStyle": {"rgbColor": {"red": 1.0, "green": 0.0, "blue": 0.0}},
            "textFormat": {"bold": True},
        }
        fields = "userEnteredFormat.backgroundColorStyle,userEnteredFormat.textFormat.bold"
        self.assertEqual(format_diff(before, after, fields), "太字 なし → true")
        self.assertEqual(format_diff(after, after, fields), "変更なし")
        # Read-back borders carry the deprecated width and color; only style and the drawn color count.
        read = {
            "borders": {"top": {"style": "SOLID", "width": 1, "color": {"blue": 1}, "colorStyle": {"rgbColor": {}}}}
        }
        self.assertEqual(
            format_diff(read, {"borders": {"top": {"style": "SOLID"}}}, "userEnteredFormat.borders.top"), "変更なし"
        )
        self.assertEqual(format_diff(read, {}, "userEnteredFormat.borders"), '上罫線 "SOLID" → なし')

    def test_range_borders_show_each_cell_edge_and_nothing_else(self):
        from spsheet_write.changes import border_diff
        from spsheet_write.formatting import compile_format

        grid = dict(sheetId=0, startRowIndex=0, endRowIndex=2, startColumnIndex=0, endColumnIndex=1)
        request = compile_format(
            grid, {"borders": {"outer": {"style": "SOLID"}, "innerHorizontal": {"style": "DASHED", "color": "#ff0000"}}}
        )
        request = request["updateBorders"]
        solid = {"style": "SOLID", "width": 1, "colorStyle": {"rgbColor": {}}}
        previous = {
            (0, 0, 0): {
                "userEnteredFormat": {
                    "backgroundColorStyle": {"rgbColor": {"red": 1}},
                    "numberFormat": {"type": "DATE"},
                    "borders": {"top": solid, "left": solid},
                }
            },
            # The inner line is read back on the lower cell only.
            (0, 1, 0): {
                "userEnteredFormat": {
                    "borders": {"top": {"style": "DASHED", "colorStyle": {"rgbColor": {"red": 1}}}, "left": solid}
                }
            },
        }
        self.assertEqual(border_diff(previous, request, 0, 0), '右罫線 なし → "SOLID"')
        self.assertEqual(border_diff(previous, request, 1, 0), '下罫線 なし → "SOLID"　右罫線 なし → "SOLID"')
        previous[0, 1, 0]["userEnteredFormat"]["borders"]["top"]["style"] = "SOLID"
        self.assertEqual(
            border_diff(previous, request, 0, 0), '下罫線 "SOLID" #ff0000 → "DASHED" #ff0000　右罫線 なし → "SOLID"'
        )

    def test_conditional_and_validation_review_name_the_target(self):
        self.rules[:] = [
            {
                "ranges": [
                    {"sheetId": 0, "startRowIndex": 1, "endRowIndex": 2, "startColumnIndex": 1, "endColumnIndex": 2}
                ],
                "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": "=OLD"}]}},
            }
        ]
        for action, expected in (
            ("update", ("更新するルール　[0]　変更前 範囲 '明細'!B2", "=OLD", "変更後 範囲 '明細'!B2", "=NEW")),
            ("delete", ("削除するルール　[0] 範囲 '明細'!B2", "=OLD")),
            ("add", ("追加するルール　[0] 範囲 '明細'!B2", "=NEW")),
        ):
            with self.subTest(action):
                extra = {} if action == "delete" else {"formula": "=NEW", "style": {"bold": True}}
                if action != "add":
                    extra |= {"action": action, "index": 0}
                reviewed = cli.target(self.http, plan(op("conditional", range="B2") | extra))
                text = "\n".join(r.text for r in reviewed.ticket.render_model)
                for part in expected:
                    self.assertIn(part, text)
        self.required = "dataValidation"
        self.cells["B2"] = {
            "dataValidation": {
                "showCustomUi": True,
                "strict": True,
                "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "a"}]},
            }
        }
        reviewed = cli.target(self.http, plan(op("validation", range="B2", choices=["a"])))
        self.assertIn("B2　変更なし　", "\n".join(r.text for r in reviewed.ticket.render_model))
        self.http.batch_update.assert_not_called()
