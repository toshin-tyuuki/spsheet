import argparse
import json
import unittest
from unittest.mock import patch

from spsheet_get import check, redact, structure
from spsheet_get.redact import Pseudonyms, limited


class CellPseudonymTest(unittest.TestCase):
    def test_value_alias_is_deterministic_and_scoped_by_group_type_and_project_key(self):
        one = Pseudonyms(b"a" * 32)
        same_key = Pseudonyms(b"a" * 32)
        other_key = Pseudonyms(b"b" * 32)
        alias = one.cell_value("student", "string", "123")
        self.assertEqual(alias, same_key.cell_value("student", "string", "123"))
        self.assertNotEqual(alias, one.cell_value("staff", "string", "123"))
        self.assertNotEqual(alias, one.cell_value("student", "number", 123))
        self.assertNotEqual(alias, other_key.cell_value("student", "string", "123"))
        self.assertRegex(alias, r"^[A-Z2-7]{20}$")


class PseudonymShapeTest(unittest.TestCase):
    def test_keyed_labels_match_across_documents_of_one_project(self):
        one = Pseudonyms(b"a" * 32)
        same_project = Pseudonyms(b"a" * 32)
        other_project = Pseudonyms(b"b" * 32)
        label = one.spreadsheet("book-1")
        self.assertEqual(label, same_project.spreadsheet("book-1"))
        self.assertNotEqual(label, other_project.spreadsheet("book-1"))
        self.assertTrue(redact.is_keyed_book_pseudonym(label))
        self.assertTrue(redact.is_book_pseudonym(label))
        one.remember(
            "book-1",
            {"sheets": [{"name": "明細", "sheet_id": 0}], "named_ranges": [{"name": "Tax", "namedRangeId": "nr1"}]},
        )
        self.assertTrue(redact.is_keyed_sheet_pseudonym(one.sheet("book-1", "明細")))
        self.assertTrue(redact.is_keyed_named_range_pseudonym(one.named_range("book-1", "Tax")))

    def test_tab_only_update_keeps_the_known_named_ranges(self):
        names = Pseudonyms(b"a" * 32)
        tax = [{"name": "Tax", "namedRangeId": "nr1"}]
        names.remember("book-1", {"sheets": [{"name": "旧", "sheet_id": 0}], "named_ranges": tax})
        label = names.named_range("book-1", "Tax")
        names.remember("book-1", {"sheets": [{"name": "新", "sheet_id": 0}]})
        self.assertEqual(names.named_range("book-1", "Tax"), label)
        self.assertTrue(redact.is_keyed_sheet_pseudonym(names.sheet("book-1", "新")))
        self.assertFalse(redact.is_keyed_sheet_pseudonym(names.sheet("book-1", "旧")))
        # A structure read that finds no named range removes them.
        names.remember("book-1", {"sheets": [], "named_ranges": []})
        self.assertNotEqual(names.named_range("book-1", "Tax"), label)

    def test_digits_only_ten_digit_label_is_keyed_not_numbered(self):
        label = "<spreadsheet-0123456789>"
        self.assertTrue(redact.is_keyed_book_pseudonym(label))
        self.assertTrue(redact.is_book_pseudonym(label))

    def test_numbered_labels_are_document_local_not_keyed(self):
        # Numbering restarts in each document: the same numbered label from
        # two documents is document-local in both, never project-stable.
        for index in (1, 12, 123456789):
            book = redact.numbered_book_pseudonym(index)
            self.assertTrue(redact.is_book_pseudonym(book))
            self.assertFalse(redact.is_keyed_book_pseudonym(book))
        sheet = redact.numbered_sheet_pseudonym(2)
        self.assertFalse(redact.is_keyed_sheet_pseudonym(sheet))
        self.assertFalse(redact.is_sheet_pseudonym(sheet))
        named = redact.numbered_named_range_pseudonym(3)
        self.assertFalse(redact.is_keyed_named_range_pseudonym(named))

    def test_folder_name_drops_only_the_brackets(self):
        label = Pseudonyms(b"a" * 32).spreadsheet("book-1")
        folder = redact.book_label_folder_name(label)
        self.assertEqual(folder, label[1:-1])
        self.assertTrue(redact.is_book_folder_name(folder))
        self.assertFalse(redact.is_book_folder_name(label))
        with self.assertRaises(ValueError):
            redact.book_label_folder_name("シート1")


class RedactStructureTest(unittest.TestCase):
    def test_limited_output_masks_authored_strings_and_keeps_structure(self):
        sid = "abcdefghijklmnopqrstuv"
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": sid,
                    "title": "機密の売上シート",
                    "overview": [{"sheet": "顧客名簿", "formula_groups": 1, "refers_to": ["社内単価"]}],
                    "named_ranges": [{"name": "VIP顧客", "range": "'顧客名簿'!A1:A20"}],
                    "sheets": [
                        {
                            "name": "顧客名簿",
                            "sheet_id": 817,
                            "grid_extraction": "metadata_only_data_source",
                            "formulas": [{"formula": "=IF(A1=\"A\",'社内単価'!B2,0)", "count": 2, "ranges": ["C1:C2"]}],
                            "dependencies": [{"reference": "社内単価", "ranges": ["C1:C2"]}],
                            "data_validations": [
                                {
                                    "type": "ONE_OF_LIST",
                                    "values": ["重要顧客"],
                                    "input_message": "顧客の区分",
                                    "ranges": ["A1:A20"],
                                }
                            ],
                            "conditional_formats": [
                                {"ranges": ["'顧客名簿'!A1:A20"], "type": "TEXT_EQ", "values": ["機密条件"]}
                            ],
                        }
                    ],
                }
            ],
        }

        result = limited(document)
        text = str(result)
        self.assertNotIn(sid, text)
        for secret in (
            "機密の売上シート",
            "顧客名簿",
            "社内単価",
            "VIP顧客",
            "特別顧客",
            "重要顧客",
            "顧客の区分",
            "機密条件",
        ):
            self.assertNotIn(secret, text)
        sheet = result["spreadsheets"][0]["sheets"][0]
        self.assertEqual(sheet["name"], "シート1")
        self.assertEqual(sheet["sheet_id"], 817)
        self.assertEqual(sheet["grid_extraction"], "metadata_only_data_source")
        self.assertEqual(sheet["formulas"][0]["count"], 2)
        self.assertEqual(sheet["formulas"][0]["ranges"], ["C1:C2"])
        self.assertIn('"〈伏せ字〉"', sheet["formulas"][0]["formula"])
        self.assertIn("sheet_ref", sheet["formulas"][0]["formula"])
        self.assertEqual(sheet["data_validations"][0]["values"][0], "〈伏せ字〉")
        self.assertEqual(document["spreadsheets"][0]["sheets"][0]["name"], "顧客名簿")

    def test_table_column_names_share_the_formula_alias(self):
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "a" * 30,
                    "sheets": [
                        {
                            "name": "Sheet1",
                            "sheet_id": 0,
                            "formulas": [
                                {"formula": "=SUM(orders[Amount])+orders[amount]", "count": 1, "ranges": ["A1"]}
                            ],
                            "tables": [
                                {
                                    "name": "orders",
                                    "range": "'Sheet1'!A1:B2",
                                    "column_properties": [
                                        {"column_index": 0, "column_name": "Amount", "column_type": "NUMBER"},
                                        {"column_index": 1, "column_name": "秘密度", "column_type": "TEXT"},
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        result = limited(document)
        text = str(result)
        self.assertNotIn("Amount", text)
        self.assertNotIn("秘密度", text)
        sheet = result["spreadsheets"][0]["sheets"][0]
        self.assertEqual(sheet["formulas"][0]["formula"], "=SUM(表1[項目1])+表1[項目1]")
        columns = sheet["tables"][0]["column_properties"]
        self.assertEqual(columns[0]["column_name"], "項目1")
        self.assertEqual(columns[1]["column_name"], "項目2")

    def test_setting_dependencies_wrong_types_do_not_break_limited_output(self):
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "a" * 30,
                    "sheets": [
                        {
                            "name": "Sheet1",
                            "sheet_id": 0,
                            "setting_dependencies": [
                                {
                                    "location": None,
                                    "dependencies": {
                                        "sheets": "売上",
                                        "imports": {"x": 1},
                                        "dynamic": True,
                                        "resolution": ["x"],
                                        "parse_status": 3,
                                    },
                                },
                                {
                                    "location": {"conditional_format_index": "0", "validation_ranges": "A1"},
                                    "dependencies": {
                                        "sheets": ["売上", 1],
                                        "imports": [{"spreadsheet_id": "<spreadsheet-abc>", "resolved": True}, "junk"],
                                        "resolution": "Resolved",
                                        "parse_status": "parsed",
                                    },
                                },
                                "junk",
                                {"dependencies": "nope"},
                            ],
                        }
                    ],
                }
            ],
        }
        result = limited(document)
        entries = result["spreadsheets"][0]["sheets"][0]["setting_dependencies"]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["location"], {})
        self.assertEqual(entries[0]["dependencies"]["sheets"], [])
        self.assertEqual(entries[0]["dependencies"]["imports"], [])
        self.assertEqual(entries[0]["dependencies"]["resolution"], "Unresolved")
        self.assertEqual(entries[0]["dependencies"]["parse_status"], "unsupported")
        self.assertEqual(entries[1]["location"], {})
        self.assertEqual(entries[1]["dependencies"]["resolution"], "Resolved")

    def test_limited_output_replaces_unknown_grid_status_with_a_fixed_value(self):
        result = limited(
            {
                "format_version": 2,
                "spreadsheets": [
                    {"spreadsheet_id": "a" * 30, "sheets": [{"name": "private", "grid_extraction": "private/path"}]}
                ],
            }
        )
        sheet = result["spreadsheets"][0]["sheets"][0]
        self.assertEqual(sheet["grid_extraction"], "unavailable_grid_state")
        self.assertNotIn("private/path", str(result))

    def test_limited_output_keeps_only_fixed_formula_resolution_states(self):
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "a" * 30,
                    "sheets": [
                        {
                            "name": "S",
                            "formula_analysis_issues": [
                                {
                                    "cell": "A1",
                                    "unparsed": False,
                                    "warnings": ["private detail", "IMPORTRANGE"],
                                    "resolution": "Ambiguous",
                                    "classification": "parsed",
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        result = limited(document)
        issue = result["spreadsheets"][0]["sheets"][0]["formula_analysis_issues"][0]
        self.assertEqual(
            (issue["resolution"], issue["classification"], issue["warnings"]),
            ("Ambiguous", "parsed", ["解析情報", "IMPORTRANGE"]),
        )
        self.assertNotIn("private detail", str(result))

    def test_short_and_quoted_sheet_names_do_not_break_formula_syntax(self):
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "a" * 30,
                    "title": "秘密",
                    "sheets": [
                        {
                            "name": "A",
                            "sheet_id": 1,
                            "formulas": [
                                {"formula": "=IF(A1=\"A\",'顧客''s'!B1,1)", "count": 1, "ranges": ["C1"]},
                                {"formula": '=IF(A1="秘密\\x,', "count": 1, "ranges": ["D1"]},
                            ],
                        }
                    ],
                }
            ],
        }
        result = limited(document)
        formulas = result["spreadsheets"][0]["sheets"][0]["formulas"]
        self.assertEqual(formulas[0]["formula"], "=IF(A1=\"〈伏せ字〉\",'sheet_ref'!B1,1)")
        self.assertEqual(formulas[1]["formula"], "=〈数式を非開示〉")
        self.assertNotIn("秘密", str(result))

    def test_imports_whole_sheet_ranges_and_gradient_constants(self):
        from benchmarks.structure_fixture import CHILD_ID, ROOT_ID, SyntheticClient

        args = argparse.Namespace(
            spreadsheet_id=ROOT_ID,
            follow_id=[],
            header=[],
            chunk_rows=None,
            mask_ids=False,
            disclosure="limited",
            include_setting_values=False,
        )
        with patch.object(structure, "Progress"):
            raw, failed = structure.extract(SyntheticClient(3), args)
        self.assertEqual(failed, 0)
        for private in (ROOT_ID, CHILD_ID, "Summary", "Data", "Metrics", "Source"):
            self.assertNotIn(private, raw)
        doc = json.loads(raw)
        self.assertEqual(check.reasons_not_default(doc), [])
        sheet = doc["spreadsheets"][0]["sheets"][0]
        refs = [dep["reference"] for dep in sheet["dependencies"]]
        self.assertIn("シート2", refs)
        self.assertIn({"spreadsheet_id": doc["unfollowed_import_ids"][0], "resolved": True}, refs)
        sheet["conditional_formats"] = [
            {"ranges": ["'シート2'"], "gradient": {"maxpoint": {"type": "NUMBER", "value": "sensitive"}}}
        ]
        result = limited(doc)
        self.assertNotIn("sensitive", str(result))
        self.assertEqual(result["spreadsheets"][0]["sheets"][0]["conditional_formats"][0]["ranges"], ["シート2"])

    def test_limited_output_masks_chart_text_and_keeps_banding(self):
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "a" * 30,
                    "sheets": [
                        {
                            "name": "秘密シート",
                            "sheet_id": 0,
                            "charts": [
                                {
                                    "chart_id": 7,
                                    "kind": "COLUMN",
                                    "title": "秘密の題名",
                                    "subtitle": "秘密の副題",
                                    "legend_position": "BOTTOM_LEGEND",
                                    "domain_axis_titles": ["秘密軸"],
                                    "sources": ["'秘密シート'!A1:A11"],
                                    "anchor": "'秘密シート'!D1",
                                }
                            ],
                            "banded_ranges": [
                                {
                                    "banded_range_id": 42,
                                    "range": "'秘密シート'!A1:F20",
                                    "row_properties": {
                                        "firstBandColorStyle": {"rgbColor": {"red": 1}},
                                        "bogus": {"rgbColor": {"red": 1}},
                                    },
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        result = limited(document)
        text = str(result)
        self.assertNotIn("秘密", text)
        sheet = result["spreadsheets"][0]["sheets"][0]
        chart = sheet["charts"][0]
        self.assertEqual(chart["chart_id"], 7)
        self.assertEqual(chart["kind"], "COLUMN")
        self.assertEqual(chart["title"], "〈伏せ字〉")
        self.assertEqual(chart["domain_axis_titles"], ["〈伏せ字〉"])
        self.assertEqual(chart["sources"], ["シート1!A1:A11"])
        self.assertEqual(sheet["banded_ranges"][0]["range"], "シート1!A1:F20")
        self.assertEqual(sheet["banded_ranges"][0]["row_properties"], {"firstBandColorStyle": {"rgbColor": {"red": 1}}})

    def test_extract_applies_limited_disclosure_to_compact_v2_output(self):
        sid = "a" * 30
        extracted = {
            "spreadsheet_id": sid,
            "title": "秘密表",
            "named_ranges": [],
            "sheets": [
                {
                    "properties": {
                        "title": "A",
                        "sheetId": 91,
                        "sheetType": "GRID",
                        "gridProperties": {"rowCount": 5, "columnCount": 3},
                    },
                    "grid_extraction": "metadata_only_data_source",
                    "formulas": [{"formula": '=IF(A1="秘密",A2,0)', "count": 1, "ranges": ["A1"]}],
                    "dependencies": [],
                    "errors": [],
                    "data_validations": [],
                    "conditional_formats": [],
                    "dynamic_references": [],
                    "formula_analysis_issues": [],
                    "setting_dependencies": [],
                }
            ],
        }

        class Progress:
            def close(self, _finished):
                pass

        args = argparse.Namespace(
            spreadsheet_id=sid,
            follow_id=[],
            header=[],
            mask_ids=True,
            disclosure="limited",
            include_setting_values=False,
        )
        with (
            patch.object(structure, "Progress", Progress),
            patch.object(structure, "inspect_one", return_value=(extracted, set())),
        ):
            text, failed = structure.extract(object(), args)
        parsed = json.loads(text)
        self.assertEqual(failed, 0)
        self.assertNotIn("秘密", text)
        sheet = parsed["spreadsheets"][0]["sheets"][0]
        self.assertEqual(sheet["sheet_id"], 91)
        self.assertEqual(sheet["grid_extraction"], "metadata_only_data_source")
        self.assertIn('"〈伏せ字〉"', sheet["formulas"][0]["formula"])

    def test_limited_overview_keeps_unresolved_and_ambiguous_counts(self):
        doc = {
            "spreadsheets": [
                {
                    "spreadsheet_id": "a" * 30,
                    "overview": [
                        {
                            "sheet": "Secret",
                            "rows": 5,
                            "cols": 3,
                            "formula_groups": 2,
                            "formula_cells": 2,
                            "error_cells": 0,
                            "unresolved_cells": 3,
                            "ambiguous_cells": 2,
                        }
                    ],
                    "sheets": [{"name": "Secret", "sheet_id": 0, "formulas": []}],
                }
            ]
        }
        out = limited(doc)
        overview = out["spreadsheets"][0]["overview"][0]
        self.assertEqual(overview["unresolved_cells"], 3)
        self.assertEqual(overview["ambiguous_cells"], 2)
        self.assertNotIn("Secret", str(out))

    def test_full_disclosure_extract_runs_to_v2_once(self):
        from spsheet_get import compact
        from spsheet_get.redact import Pseudonyms

        sid = "a" * 30
        extracted = {
            "spreadsheet_id": sid,
            "title": "表",
            "named_ranges": [],
            "sheets": [
                {
                    "properties": {
                        "title": "A",
                        "sheetId": 0,
                        "sheetType": "GRID",
                        "gridProperties": {"rowCount": 2, "columnCount": 2},
                    },
                    "grid_extraction": "complete",
                    "formulas": [],
                    "dependencies": [],
                    "errors": [],
                    "data_validations": [],
                    "conditional_formats": [],
                    "dynamic_references": [],
                    "formula_analysis_issues": [],
                    "setting_dependencies": [],
                }
            ],
        }

        class Progress:
            def close(self, _finished):
                pass

        names = Pseudonyms(b"k" * 32)
        args = argparse.Namespace(
            spreadsheet_id=sid,
            follow_id=[],
            header=[],
            mask_ids=False,
            disclosure="full",
            include_setting_values=False,
            pseudonyms=names,
        )
        with (
            patch.object(structure, "Progress", Progress),
            patch.object(structure, "inspect_one", return_value=(extracted, set())),
            patch.object(compact, "to_v2", wraps=compact.to_v2) as to_v2,
        ):
            structure.extract(object(), args)
        self.assertEqual(to_v2.call_count, 1)
        self.assertIsNotNone(names.resolve(sid, "sheet", "A"))

    def test_ranges_reject_invalid_unquoted_sheet_prefixes(self):
        from spsheet_get import redact, syntax

        sheets = {"顧客's": "シート1", "2026-04": "シート2"}
        self.assertEqual(syntax.parse_sheet_prefix("'顧客''s'!"), ("顧客's", True))
        self.assertEqual(syntax.parse_sheet_prefix("集計表!"), ("集計表", False))
        self.assertIsNone(syntax.parse_sheet_prefix("2026-04!"))
        self.assertIsNone(syntax.parse_sheet_prefix("重要!集計!"))
        self.assertEqual(syntax.format_sheet_prefix("シート1", True), "'シート1'!")
        self.assertEqual(syntax.format_sheet_prefix("シート1", False), "シート1!")
        self.assertEqual(redact._ranges("'顧客''s'!A1:A20", sheets), "シート1!A1:A20")
        self.assertEqual(redact._ranges("'2026-04'!A1:A20", sheets), "シート2!A1:A20")
        self.assertEqual(redact._ranges("2026-04!A1:A20", sheets), "range_ref")


if __name__ == "__main__":
    unittest.main()
