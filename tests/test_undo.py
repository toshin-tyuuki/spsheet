"""Synthetic tests for pure undo payload building, planning and conflict checks."""

import json
import unittest
from types import SimpleNamespace

from spsheet_core import access
from spsheet_write import undo
from spsheet_write.changes import (
    ChangePlan,
    Reviewed,
    ReviewError,
    _kept_cell,
    approval_groups,
    selected_plan,
)

SID = "abcdefghijklmnopqrstuv"
TABS = {"明細": 0, "別": 1}


def make_plan(changes, tabs=None):
    return ChangePlan(SID, "合成目的", dict(tabs or TABS), changes)


def write(sheet, range_text, values):
    return dict(op="write", sheet=sheet, range=range_text, values=values)


def note(sheet, range_text, text):
    return dict(op="note", sheet=sheet, range=range_text, text=text)


def reviewed(previous):
    return Reviewed("合成", None, previous)


def entered_cell(value, **extra):
    cell = {"userEnteredValue": value}
    cell.update(extra)
    return cell


def payload_cells(build):
    return json.loads(build.payload)["cells"]


class BuildUndoPayloadTest(unittest.TestCase):
    def test_string_overwrite_records_old_value_and_applied_digest(self):
        plan = make_plan([write("明細", "B2", [["new"]])])
        result = undo.build_undo_payload(plan, reviewed({(0, 1, 1): entered_cell({"stringValue": "old"})}))
        self.assertIsNone(result.reason)
        self.assertEqual(result.cell_count, 1)
        self.assertEqual(result.excluded, ())
        self.assertEqual(payload_cells(result), [[0, 1, 1, {"stringValue": "old"}]])
        self.assertEqual(json.loads(result.payload)["applied_digest"], result.applied_digest)
        self.assertEqual(access._undo_cell_count(result.payload), 1)
        self.assertTrue(
            undo.matches_applied_state(result.payload, reviewed({(0, 1, 1): entered_cell({"stringValue": "new"})}))
        )

    def test_number_bool_and_formula_old_values(self):
        for before, after in (
            ({"numberValue": 2}, [[3]]),
            ({"boolValue": True}, [[False]]),
            ({"formulaValue": "=A1"}, [[9]]),
        ):
            with self.subTest(before=before):
                plan = make_plan([write("明細", "A1", after)])
                result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): entered_cell(before)}))
                self.assertEqual(payload_cells(result), [[0, 0, 0, before]])

    def test_only_values_that_can_be_written_back_are_recorded(self):
        limit = 2**53 - 1
        for before, restorable in (
            ({"userEnteredValue": {"numberValue": limit}}, True),
            ({"userEnteredValue": {"numberValue": -limit}}, True),
            ({"userEnteredValue": {"numberValue": limit + 1}}, False),
            ({"userEnteredValue": {"numberValue": -1e16}}, False),
            ({"userEnteredValue": {"formulaValue": "=A1+\n\tB1"}}, True),
            ({"userEnteredValue": {"formulaValue": "=A1+\u200bB1"}}, False),
            ({"note": "a\u200bb"}, False),
        ):
            with self.subTest(before=before):
                change = note("明細", "A1:A2", "new") if "note" in before else write("明細", "A1:A2", [[1], [1]])
                previous = reviewed({(0, 0, 0): before, (0, 1, 0): entered_cell({"stringValue": "old"})})
                result = undo.build_undo_payload(make_plan([change]), previous)
                self.assertEqual(result.reason, None if restorable else "unrestorable")
                if restorable:
                    undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
                else:
                    self.assertIsNone(result.payload)

    def test_number_digest_treats_int_and_float_alike(self):
        plan = make_plan([write("明細", "A1", [[3]])])
        result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): entered_cell({"numberValue": 2.0})}))
        self.assertTrue(
            undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): entered_cell({"numberValue": 3.0})}))
        )
        self.assertFalse(
            undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): entered_cell({"numberValue": 4.0})}))
        )

    def test_value_erasure_records_old_and_applies_blank(self):
        plan = make_plan([write("明細", "A1", [[None]])])
        result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): entered_cell({"stringValue": "old"})}))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {"stringValue": "old"}]])
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed({})))
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes[0]["values"], [["old"]])

    def test_empty_string_write_matches_a_blank_cell(self):
        plan = make_plan([write("明細", "A1", [[""]])])
        result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): entered_cell({"stringValue": "old"})}))
        for current in ({}, {(0, 0, 0): entered_cell({"stringValue": ""})}):
            self.assertTrue(undo.matches_applied_state(result.payload, reviewed(current)))
        self.assertFalse(
            undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): entered_cell({"stringValue": "later"})}))
        )

    def test_write_on_blank_records_empty_object(self):
        plan = make_plan([write("明細", "A1", [["new"]])])
        result = undo.build_undo_payload(plan, reviewed({}))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {}]])
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes, [write("明細", "A1", [[None]])])

    def test_unchanged_write_cell_is_not_recorded(self):
        plan = make_plan([write("明細", "A1", [["same"]])])
        result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): entered_cell({"stringValue": "same"})}))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "empty")

    def test_only_changed_cells_in_a_rectangle_are_recorded(self):
        plan = make_plan([write("明細", "A1:B1", [["keep", "new"]])])
        previous = {(0, 0, 0): entered_cell({"stringValue": "keep"}), (0, 0, 1): entered_cell({"stringValue": "old"})}
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertEqual(payload_cells(result), [[0, 0, 1, {"stringValue": "old"}]])

    def test_note_set_clear_and_no_note_recording(self):
        plan = make_plan([note("明細", "A1", "new")])
        result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): {"note": "old"}}))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {"note": "old"}]])
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): {"note": "new"}})))
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes, [note("明細", "A1", "old")])

        clearing = make_plan([note("明細", "A1", None)])
        result = undo.build_undo_payload(clearing, reviewed({(0, 0, 0): {"note": "old"}}))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {"note": "old"}]])
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed({})))
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes, [note("明細", "A1", "old")])

        fresh = undo.build_undo_payload(plan, reviewed({}))
        self.assertEqual(payload_cells(fresh), [[0, 0, 0, {"note": ""}]])
        restored = undo.build_undo_plan(fresh.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes, [note("明細", "A1", None)])

    def test_unchanged_note_is_not_recorded(self):
        plan = make_plan([note("明細", "A1", "same")])
        result = undo.build_undo_payload(plan, reviewed({(0, 0, 0): {"note": "same"}}))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "empty")

    def test_write_only_trial_never_records_or_checks_note(self):
        plan = make_plan([write("明細", "A1", [["new"]])])
        previous = {(0, 0, 0): entered_cell({"stringValue": "old"}, note="keep")}
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {"stringValue": "old"}]])
        later = {(0, 0, 0): entered_cell({"stringValue": "new"}, note="changed later")}
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed(later)))
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual([op["op"] for op in restored.changes], ["write"])

    def test_note_only_trial_never_records_or_checks_value(self):
        plan = make_plan([note("明細", "A1", "new")])
        previous = {(0, 0, 0): entered_cell({"stringValue": "keep"}, note="old")}
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {"note": "old"}]])
        later = {(0, 0, 0): entered_cell({"stringValue": "changed later"}, note="new")}
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed(later)))

    def test_both_fields_with_old_value_record_both(self):
        plan = make_plan([write("明細", "A1", [["new"]]), note("明細", "A1", "new note")])
        previous = {(0, 0, 0): entered_cell({"stringValue": "old"}, note="old note")}
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {"stringValue": "old", "note": "old note"}]])
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes, [write("明細", "A1", [["old"]]), note("明細", "A1", "old note")])

    def test_both_fields_on_blank_cell_are_excluded_as_ambiguous(self):
        plan = make_plan(
            [write("明細", "A1", [["new"]]), note("明細", "A1", "new note"), write("別", "A1", [["other"]])]
        )
        result = undo.build_undo_payload(plan, reviewed({}))
        # One excluded cell makes the whole attempt ineligible: no partial
        # payload for the other tab, but its exclusion reason is kept.
        self.assertIsNone(result.payload)
        self.assertIsNone(result.applied_digest)
        self.assertEqual(result.cell_count, 0)
        self.assertEqual(result.reason, "excluded")
        self.assertEqual(result.excluded, (undo.ExcludedCell(0, 0, 0, "cell", "ambiguous_blank"),))

    def test_blank_value_with_unchanged_note_is_not_ambiguous(self):
        plan = make_plan([write("明細", "A1", [["new"]]), note("明細", "A1", None)])
        result = undo.build_undo_payload(plan, reviewed({}))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {}]])
        self.assertEqual(result.excluded, ())

    def test_rich_chip_pivot_and_computed_cells_are_excluded(self):
        plan = make_plan([write("明細", "A1:D1", [["a", "b", "c", "d"]]), write("別", "A1", [["e"]])])
        previous = {
            (0, 0, 0): entered_cell({"stringValue": "old"}, textFormatRuns=True),
            (0, 0, 1): entered_cell({"stringValue": "old"}, chipRuns=True),
            (0, 0, 2): entered_cell({"stringValue": "old"}, pivotTable=True),
            (0, 0, 3): {"effectiveValue": {"numberValue": 1}},
        }
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertIsNone(result.payload)
        self.assertIsNone(result.applied_digest)
        self.assertEqual(result.cell_count, 0)
        self.assertEqual(result.reason, "excluded")
        self.assertEqual(
            [(item.field, item.reason) for item in result.excluded],
            [("value", "text_runs"), ("value", "chip"), ("cell", "generated_table"), ("value", "computed_only")],
        )

    def test_malformed_before_values_are_excluded_without_leaking(self):
        secret = "sentinel-value"
        plan = make_plan([write("明細", "A1:B1", [["a", "b"]]), note("明細", "C1", "n"), write("別", "A1", [["ok"]])])
        previous = {
            (0, 0, 0): entered_cell({"numberValue": secret}),
            (0, 0, 1): entered_cell({"stringValue": secret, "numberValue": 1}),
            (0, 0, 2): {"note": 7},
        }
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertIsNone(result.payload)
        self.assertIsNone(result.applied_digest)
        self.assertEqual(result.cell_count, 0)
        self.assertEqual(result.reason, "excluded")
        self.assertEqual(
            [item.reason for item in result.excluded], ["malformed_value", "malformed_value", "malformed_note"]
        )
        self.assertNotIn(secret, repr(result))
        self.assertNotIn("7", json.dumps([item.reason for item in result.excluded]))

    def test_unsupported_trials_build_nothing(self):
        mixed = make_plan(
            [write("明細", "A1", [["new"]]), dict(op="format", sheet="明細", range="B1", style={"bold": True})]
        )
        result = undo.build_undo_payload(mixed, reviewed({}))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "unsupported_trial")

        appended = make_plan([dict(op="append", sheet="明細", values=[["new"]])])
        self.assertEqual(undo.build_undo_payload(appended, reviewed({})).reason, "unsupported_trial")

        created = make_plan(
            [dict(op="add", sheet="新規", rows=10, cols=2), write("新規", "A1", [["new"]])], tabs={"明細": 0}
        )
        self.assertEqual(undo.build_undo_payload(created, reviewed({})).reason, "unsupported_trial")

    def test_selected_subset_only_records_selected_operations(self):
        first = dict(write("明細", "A1", [["one"]]), group="first")
        second = dict(write("明細", "A2", [["two"]]), group="second")
        source = make_plan([first, second])
        chosen = selected_plan(source, approval_groups(source), [True, False])
        result = undo.build_undo_payload(chosen, reviewed({}))
        self.assertEqual(payload_cells(result), [[0, 0, 0, {}]])

    def test_duplicate_targets_and_bad_shapes_build_nothing(self):
        fake = SimpleNamespace(tabs=TABS, changes=[write("明細", "A1", [["a"]]), write("明細", "A1", [["b"]])])
        result = undo.build_undo_payload(fake, reviewed({}))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "unsupported_trial")
        for bad_plan, bad_reviewed in (
            (None, reviewed({})),
            (make_plan([write("明細", "A1", [["a"]])]), None),
            (make_plan([write("明細", "A1", [["a"]])]), reviewed(None)),
            (make_plan([write("明細", "A1", [["a"]])]), reviewed({(0, 0, 0): "broken"})),
        ):
            result = undo.build_undo_payload(bad_plan, bad_reviewed)
            self.assertIsNone(result.payload)
            self.assertNotIn("broken", repr(result))

    def test_cell_limit_rejects_the_whole_payload(self):
        rows = [["v"] * 71 for _ in range(71)]
        plan = make_plan([write("明細", "A1:BS71", rows)])
        result = undo.build_undo_payload(plan, reviewed({}))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "too_many_cells")

    def test_byte_limit_rejects_the_whole_payload(self):
        plan = make_plan([write("明細", "A1", [["new"]])])
        previous = {(0, 0, 0): entered_cell({"stringValue": "a" * (access.UNDO_MAX_BYTES + 1)})}
        result = undo.build_undo_payload(plan, reviewed(previous))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "too_large")
        self.assertNotIn("a" * 64, repr(result))

    def test_every_limit_is_announced_before_approval_and_untracked_trials_are_not(self):
        over = [["new"] for _ in range(access.UNDO_MAX_CELLS + 1)]
        big = entered_cell({"stringValue": "a" * (access.UNDO_MAX_BYTES + 1)})
        column = write("明細", f"A1:A{len(over)}", over)
        notices = {}
        for name, changes, previous in (
            ("cells", [column], {}),
            ("bytes", [write("明細", "A1", [["new"]])], {(0, 0, 0): big}),
            ("untracked", [column, {"op": "freeze", "sheet": "明細"}], {}),
            ("unchanged", [write("明細", "A1", [[None]])], {}),
        ):
            fake = SimpleNamespace(spreadsheet_id=SID, tabs=TABS, changes=changes)
            notices[name] = undo.undo_notice(undo.build_undo_payload(fake, reviewed(previous)).reason)
        self.assertTrue(notices["cells"] and notices["bytes"])
        self.assertNotEqual(notices["cells"], notices["bytes"])
        self.assertEqual((notices["untracked"], notices["unchanged"]), ("", ""))
        self.assertTrue(undo.undo_notice("a_reason_added_later"))
        self.assertEqual(undo.undo_notice(None), "")

    def test_huge_note_range_is_rejected_before_expanding_it(self):
        # A duck-typed plan: ChangePlan compilation would itself walk the
        # range, so this isolates build_undo_payload's own bound. The range
        # spans far more than the limit, yet only the first cells up to the
        # limit may be materialised before the early rejection.
        fake = SimpleNamespace(tabs=TABS, changes=[note("明細", "A1:XFD1000000", "memo")])
        result = undo.build_undo_payload(fake, reviewed({}))
        self.assertIsNone(result.payload)
        self.assertIsNone(result.applied_digest)
        self.assertEqual(result.cell_count, 0)
        self.assertEqual(result.reason, "too_many_cells")
        self.assertEqual(result.excluded, ())

    def test_target_limit_counts_distinct_cells_not_fields(self):
        rows = [["new"] for _ in range(access.UNDO_MAX_CELLS)]
        changes = [
            write("明細", f"A1:A{access.UNDO_MAX_CELLS}", rows),
            note("明細", f"A1:A{access.UNDO_MAX_CELLS}", None),
        ]
        fake = SimpleNamespace(spreadsheet_id=SID, tabs=TABS, changes=changes)
        result = undo.build_undo_payload(fake, reviewed({}))
        self.assertIsNone(result.reason)
        self.assertEqual(result.cell_count, access.UNDO_MAX_CELLS)

        over = access.UNDO_MAX_CELLS + 1
        changes = [write("明細", f"A1:A{over}", [["new"] for _ in range(over)]), note("明細", f"A1:A{over}", None)]
        fake = SimpleNamespace(tabs=TABS, changes=changes)
        result = undo.build_undo_payload(fake, reviewed({}))
        self.assertIsNone(result.payload)
        self.assertEqual(result.reason, "too_many_cells")


class RestoreAndConflictTest(unittest.TestCase):
    def build(self, changes, previous):
        result = undo.build_undo_payload(make_plan(changes), reviewed(previous))
        self.assertIsNotNone(result.payload, result.reason)
        return result

    def test_restore_plan_round_trips_every_value_kind(self):
        previous = {
            (0, 0, 0): entered_cell({"stringValue": "s"}),
            (0, 0, 1): entered_cell({"numberValue": 2}),
            (0, 0, 2): entered_cell({"boolValue": False}),
            (0, 0, 3): entered_cell({"formulaValue": "=SUM(A1:A2)"}),
            (0, 1, 0): entered_cell({"stringValue": "gone"}),
            (0, 1, 2): {"note": "memo"},
        }
        result = self.build(
            [
                write("明細", "A1:D2", [[1, 1, True, 0], [None, "filled", None, "x"]]),
                note("明細", "C2", None),
                note("明細", "A2", "new memo"),
            ],
            previous,
        )
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(
            restored.changes,
            [
                write("明細", "A1:D1", [["s", 2, False, {"formula": "=SUM(A1:A2)"}]]),
                write("明細", "A2:B2", [["gone", None]]),
                note("明細", "A2", None),
                note("明細", "C2", "memo"),
                write("明細", "D2", [[None]]),
            ],
        )
        self.assertTrue(all(op["op"] in ("write", "note") for op in restored.changes))
        # Only the recorded tab enters the plan; unused tabs are dropped.
        self.assertEqual(restored.tabs, {"明細": 0})
        self.assertEqual(restored.spreadsheet_id, SID)

    def test_restore_groups_rectangles_and_splits_notes_by_text(self):
        previous = {
            (0, row, col): entered_cell({"stringValue": f"old{row}{col}"}) for row in range(2) for col in range(2)
        }
        previous[(0, 0, 0)]["note"] = "n1"
        previous[(0, 0, 1)]["note"] = "n2"
        previous[(0, 1, 0)]["note"] = "n1"
        previous[(0, 1, 1)]["note"] = "n1"
        result = self.build(
            [
                write("明細", "A1:B2", [["a", "b"], ["c", "d"]]),
                note("明細", "A1:B2", "applied"),
            ],
            previous,
        )
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        writes = [op for op in restored.changes if op["op"] == "write"]
        notes = [op for op in restored.changes if op["op"] == "note"]
        self.assertEqual(writes, [write("明細", "A1:B2", [["old00", "old01"], ["old10", "old11"]])])
        self.assertEqual(
            sorted((op["range"], op["text"]) for op in notes), [("A1", "n1"), ("A2:B2", "n1"), ("B1", "n2")]
        )

    def test_restore_accepts_parsed_dict_payload(self):
        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        restored = undo.build_undo_plan(json.loads(result.payload), spreadsheet_id=SID, tabs=TABS)
        self.assertEqual(restored.changes[0]["values"], [["old"]])
        undo.check_undo_conflicts(
            json.loads(result.payload), reviewed({(0, 0, 0): entered_cell({"stringValue": "new"})})
        )

    def test_conflict_on_any_single_value_aborts(self):
        result = self.build(
            [write("明細", "A1:B1", [["a", "b"]])],
            {(0, 0, 0): entered_cell({"stringValue": "o1"}), (0, 0, 1): entered_cell({"stringValue": "o2"})},
        )
        applied = {(0, 0, 0): entered_cell({"stringValue": "a"}), (0, 0, 1): entered_cell({"stringValue": "b"})}
        undo.check_undo_conflicts(result.payload, reviewed(applied))
        for changed in ({(0, 0, 0): entered_cell({"stringValue": "someone"})}, {}):
            current = dict(applied)
            current.update(changed)
            if not changed:
                del current[(0, 0, 1)]
            with self.assertRaises(ReviewError) as stopped:
                undo.check_undo_conflicts(result.payload, reviewed(current))
            self.assertEqual(stopped.exception.reason, "observation_changed")
            self.assertNotIn("someone", str(stopped.exception))
            self.assertFalse(undo.matches_applied_state(result.payload, reviewed(current)))

    def test_already_reverted_cell_is_a_conflict(self):
        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        with self.assertRaises(ReviewError):
            undo.check_undo_conflicts(result.payload, reviewed({(0, 0, 0): entered_cell({"stringValue": "old"})}))

    def test_conflict_on_note_only_and_unrelated_cells_ignored(self):
        result = self.build(
            [note("明細", "A1", "applied"), write("別", "A1", [["v"]])],
            {(0, 0, 0): {"note": "old"}, (1, 0, 0): entered_cell({"stringValue": "o"})},
        )
        applied = {
            (0, 0, 0): {"note": "applied"},
            (1, 0, 0): entered_cell({"stringValue": "v"}),
            (0, 5, 5): entered_cell({"stringValue": "unrelated"}),
        }
        undo.check_undo_conflicts(result.payload, applied)
        applied[(0, 0, 0)] = {"note": "edited later"}
        with self.assertRaises(ReviewError):
            undo.check_undo_conflicts(result.payload, reviewed(applied))

    def test_value_restore_conflicts_on_later_partial_format_or_chip(self):
        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        plain = {(0, 0, 0): entered_cell({"stringValue": "new"})}
        undo.check_undo_conflicts(result.payload, reviewed(plain))
        for extra in ({"textFormatRuns": True}, {"chipRuns": True}, {"textFormatRuns": [{"format": {"bold": True}}]}):
            with self.subTest(extra=extra):
                current = {(0, 0, 0): entered_cell({"stringValue": "new"}, **extra)}
                with self.assertRaises(ReviewError) as stopped:
                    undo.check_undo_conflicts(result.payload, reviewed(current))
                self.assertEqual(stopped.exception.reason, "observation_changed")
                self.assertFalse(undo.matches_applied_state(result.payload, reviewed(current)))

        erased = self.build([write("明細", "A1", [[None]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        self.assertFalse(undo.matches_applied_state(erased.payload, reviewed({(0, 0, 0): {"textFormatRuns": True}})))

    def test_value_restore_conflicts_on_later_generated_table(self):
        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        for extra in ({"pivotTable": True}, {"dataSourceTable": True}, {"pivotTable": {"source": {}}}):
            with self.subTest(extra=extra):
                current = {(0, 0, 0): entered_cell({"stringValue": "new"}, **extra)}
                self.assertFalse(undo.matches_applied_state(result.payload, reviewed(current)))

    def test_value_restore_conflicts_on_computed_only_state(self):
        erased = self.build([write("明細", "A1", [[None]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        self.assertTrue(undo.matches_applied_state(erased.payload, reviewed({})))
        computed_only = {(0, 0, 0): {"effectiveValue": {"stringValue": "new"}}}
        self.assertFalse(undo.matches_applied_state(erased.payload, reviewed(computed_only)))

        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        self.assertFalse(undo.matches_applied_state(result.payload, reviewed(computed_only)))

        # An effective value beside a real entered value (a formula result,
        # or an equal string the projection would drop) is not computed-only.
        formula = self.build(
            [write("明細", "A1", [[{"formula": "=1+1"}]])], {(0, 0, 0): entered_cell({"stringValue": "old"})}
        )
        formula_now = {(0, 0, 0): entered_cell({"formulaValue": "=1+1"}, effectiveValue={"numberValue": 2})}
        self.assertTrue(undo.matches_applied_state(formula.payload, reviewed(formula_now)))
        string_now = {(0, 0, 0): entered_cell({"stringValue": "new"}, effectiveValue={"stringValue": "new"})}
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed(string_now)))

    def test_note_only_restore_ignores_value_side_state(self):
        result = self.build(
            [note("明細", "A1", "applied")], {(0, 0, 0): entered_cell({"stringValue": "keep"}, note="old")}
        )
        later_cells = [
            entered_cell({"stringValue": "changed"}, note="applied", textFormatRuns=True),
            entered_cell({"stringValue": "changed"}, note="applied", chipRuns=True),
            entered_cell({"stringValue": "changed"}, note="applied", pivotTable=True),
            entered_cell({"stringValue": "changed"}, note="applied", dataSourceTable=True),
            {"effectiveValue": {"stringValue": "changed"}, "note": "applied"},
            {"note": "applied"},
        ]
        for cell_now in later_cells:
            with self.subTest(cell_now=sorted(cell_now)):
                self.assertTrue(undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): cell_now})))
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        self.assertEqual([op["op"] for op in restored.changes], ["note"])

    def test_both_fields_restore_conflicts_on_later_runs(self):
        result = self.build(
            [write("明細", "A1", [["new"]]), note("明細", "A1", "new note")],
            {(0, 0, 0): entered_cell({"stringValue": "old"}, note="old note")},
        )
        plain = {(0, 0, 0): entered_cell({"stringValue": "new"}, note="new note")}
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed(plain)))
        with_chip = {(0, 0, 0): entered_cell({"stringValue": "new"}, note="new note", chipRuns=True)}
        self.assertFalse(undo.matches_applied_state(result.payload, reviewed(with_chip)))

    def test_snapshot_projection_markers_reach_the_conflict_check(self):
        # Feed raw API-shaped cells through the real snapshot projection
        # (_kept_cell with the "write" kind snapshot assigns to write bands)
        # instead of hand-made previous entries.
        def projected(raw):
            return _kept_cell(raw, {"write"})

        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        plain_raw = {"userEnteredValue": {"stringValue": "new"}, "effectiveValue": {"stringValue": "new"}}
        self.assertEqual(projected(plain_raw), {"userEnteredValue": {"stringValue": "new"}})
        self.assertTrue(undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): projected(plain_raw)})))

        rich_raws = [
            {"userEnteredValue": {"stringValue": "new"}, "textFormatRuns": [{"format": {"bold": True}}]},
            {"userEnteredValue": {"stringValue": "new"}, "chipRuns": [{"chip": {}}]},
            {"userEnteredValue": {"stringValue": "new"}, "pivotTable": {"source": {}}},
            {"userEnteredValue": {"stringValue": "new"}, "dataSourceTable": {}},
        ]
        for raw in rich_raws:
            with self.subTest(raw=sorted(raw)):
                kept = projected(raw)
                self.assertTrue(
                    any(
                        kept.get(name) is True
                        for name in ("textFormatRuns", "chipRuns", "pivotTable", "dataSourceTable")
                    )
                )
                self.assertFalse(undo.matches_applied_state(result.payload, reviewed({(0, 0, 0): kept})))

        erased = self.build([write("明細", "A1", [[None]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        computed_raw = {"effectiveValue": {"numberValue": 1}}
        self.assertEqual(projected(computed_raw), {"effectiveValue": {"numberValue": 1}})
        self.assertFalse(undo.matches_applied_state(erased.payload, reviewed({(0, 0, 0): projected(computed_raw)})))

        formula = self.build(
            [write("明細", "A1", [[{"formula": "=1+1"}]])], {(0, 0, 0): entered_cell({"stringValue": "old"})}
        )
        formula_raw = {"userEnteredValue": {"formulaValue": "=1+1"}, "effectiveValue": {"numberValue": 2}}
        self.assertTrue(undo.matches_applied_state(formula.payload, reviewed({(0, 0, 0): projected(formula_raw)})))

    def test_malformed_payloads_are_rejected_generically(self):
        secret = "sentinel-value"
        good = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        data = json.loads(good.payload)
        bad_payloads = [
            "",
            "not json",
            {},
            {"v": 2, "cells": data["cells"], "applied_digest": data["applied_digest"]},
            {"v": 1, "cells": [], "applied_digest": data["applied_digest"]},
            {"v": 1, "cells": [[0, 0, 0, {}], [0, 0, 0, {}]], "applied_digest": data["applied_digest"]},
            {"v": 1, "cells": [[0, -1, 0, {}]], "applied_digest": data["applied_digest"]},
            {"v": 1, "cells": [[True, 0, 0, {}]], "applied_digest": data["applied_digest"]},
            {
                "v": 1,
                "cells": [[0, 0, 0, {"stringValue": secret, "numberValue": 1}]],
                "applied_digest": data["applied_digest"],
            },
            {"v": 1, "cells": [[0, 0, 0, {"note": 1}]], "applied_digest": data["applied_digest"]},
            {"v": 1, "cells": data["cells"], "applied_digest": "not-a-digest"},
            {"v": 1, "cells": data["cells"]},
        ]
        for bad in bad_payloads:
            with self.subTest(bad=repr(bad)[:40]):
                with self.assertRaises(ReviewError) as stopped:
                    undo.parse_undo_payload(bad)
                self.assertEqual(stopped.exception.reason, "request_invalid")
                self.assertNotIn(secret, str(stopped.exception))
                self.assertFalse(undo.matches_applied_state(bad, reviewed({})))
                self.assertIsNone(access._undo_cell_count(json.dumps(bad)))

    def test_restore_with_unknown_tab_is_rejected_generically(self):
        result = self.build([write("別", "A1", [["new"]])], {(1, 0, 0): entered_cell({"stringValue": "old"})})
        with self.assertRaises(ReviewError) as stopped:
            undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs={"明細": 0})
        self.assertEqual(stopped.exception.reason, "request_invalid")
        self.assertNotIn("old", str(stopped.exception))

    def test_unused_non_grid_tab_does_not_block_grid_undo(self):
        # Regression: live_tabs() returns every sheet, including non-GRID
        # object sheets. Before the fix such an unused tab entered the undo
        # plan, and compiling with live metadata (which requires every plan
        # tab to be GRID) stopped the undo of unrelated GRID cells.
        from spsheet_write.changes import compile_changes

        result = self.build([write("明細", "A1", [["new"]])], {(0, 0, 0): entered_cell({"stringValue": "old"})})
        tabs = {"明細": 0, "チャート": 9}
        meta = {
            "spreadsheetId": SID,
            "sheets": [
                {
                    "properties": {
                        "sheetId": 0,
                        "title": "明細",
                        "sheetType": "GRID",
                        "gridProperties": {"rowCount": 10, "columnCount": 5},
                    }
                },
                {"properties": {"sheetId": 9, "title": "チャート", "sheetType": "OBJECT"}},
            ],
        }
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=tabs)
        self.assertEqual(restored.tabs, {"明細": 0})
        self.assertEqual(restored.changes, [write("明細", "A1", [["old"]])])
        batch = compile_changes(restored, meta)
        self.assertEqual(len(batch.requests), 1)

        # The target tab itself is still type-checked against live metadata.
        object_target = {
            "spreadsheetId": SID,
            "sheets": [
                {"properties": {"sheetId": 0, "title": "明細", "sheetType": "OBJECT"}},
            ],
        }
        with self.assertRaises(ReviewError) as stopped:
            compile_changes(restored, object_target)
        self.assertEqual(stopped.exception.reason, "target_changed")

        # Whole-mapping validation is kept: duplicate gids, an unknown
        # target gid and a bad book id still reject the whole plan.
        for bad_tabs, book in (
            ({"明細": 0, "複製": 0}, SID),
            ({"別": 1}, SID),
            ({"明細": 0, "チャート": 9}, "bad-book"),
        ):
            with self.subTest(tabs=bad_tabs, book=book):
                with self.assertRaises(ReviewError) as stopped:
                    undo.build_undo_plan(result.payload, spreadsheet_id=book, tabs=bad_tabs)
                self.assertEqual(stopped.exception.reason, "request_invalid")
                self.assertNotIn("old", str(stopped.exception))

    def test_restore_plan_compiles_through_normal_path(self):
        from spsheet_write.changes import compile_changes

        result = self.build(
            [write("明細", "A1:B1", [["new1", None]]), note("明細", "A1", "memo")],
            {
                (0, 0, 0): entered_cell({"stringValue": "old1"}, note="old memo"),
                (0, 0, 1): entered_cell({"stringValue": "old2"}),
            },
        )
        restored = undo.build_undo_plan(result.payload, spreadsheet_id=SID, tabs=TABS)
        batch = compile_changes(restored)
        fields = [request[next(iter(request))].get("fields") for request in batch.requests]
        self.assertEqual(fields, ["userEnteredValue", "note"])


if __name__ == "__main__":
    unittest.main()
