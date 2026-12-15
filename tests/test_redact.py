import unittest
import argparse
import json
from unittest.mock import patch

from spsheet_get import check, structure
from spsheet_get.redact import limited


class RedactStructureTest(unittest.TestCase):
    def test_limited_output_masks_authored_strings_and_keeps_structure(self):
        sid = "abcdefghijklmnopqrstuv"
        document = {
            "format_version": 2,
            "spreadsheets": [{
                "spreadsheet_id": sid,
                "title": "機密の売上シート",
                "overview": [{"sheet": "顧客名簿", "formula_groups": 1,
                              "refers_to": ["社内単価"]}],
                "named_ranges": [{"name": "VIP顧客", "range": "'顧客名簿'!A1:A20"}],
                "sheets": [{
                    "name": "顧客名簿", "sheet_id": 817,
                    "grid_extraction": "metadata_only_data_source",
                    "formulas": [{"formula": '=IF(A1="A",\'社内単価\'!B2,0)',
                                  "count": 2, "ranges": ["C1:C2"]}],
                    "dependencies": [{"reference": "社内単価", "ranges": ["C1:C2"]}],
                    "data_validations": [{"type": "ONE_OF_LIST", "values": ["重要顧客"],
                        "input_message": "顧客の区分", "ranges": ["A1:A20"]}],
                    "conditional_formats": [{"ranges": ["'顧客名簿'!A1:A20"],
                        "type": "TEXT_EQ", "values": ["機密条件"]}],
                }],
            }],
        }

        result = limited(document)
        text = str(result)
        self.assertNotIn(sid, text)
        for secret in ("機密の売上シート", "顧客名簿", "社内単価", "VIP顧客",
                       "特別顧客", "重要顧客", "顧客の区分", "機密条件"):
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

    def test_limited_output_replaces_unknown_grid_status_with_a_fixed_value(self):
        result = limited({"format_version": 2, "spreadsheets": [{"spreadsheet_id": "a" * 30,
                         "sheets": [{"name": "private", "grid_extraction": "private/path"}]}]})
        sheet = result["spreadsheets"][0]["sheets"][0]
        self.assertEqual(sheet["grid_extraction"], "unavailable_grid_state")
        self.assertNotIn("private/path", str(result))

    def test_limited_output_keeps_only_fixed_formula_resolution_states(self):
        document = {"format_version": 2, "spreadsheets": [{"spreadsheet_id": "a" * 30,
                    "sheets": [{"name": "S", "formula_analysis_issues": [{"cell": "A1", "unparsed": False,
                        "warnings": ["private detail"], "resolution": "Ambiguous", "classification": "parsed"}]}]}]}
        result = limited(document)
        issue = result["spreadsheets"][0]["sheets"][0]["formula_analysis_issues"][0]
        self.assertEqual((issue["resolution"], issue["classification"], issue["warnings"]),
                         ("Ambiguous", "parsed", ["解析情報"]))
        self.assertNotIn("private detail", str(result))

    def test_short_and_quoted_sheet_names_do_not_break_formula_syntax(self):
        document = {"format_version": 2, "spreadsheets": [{
            "spreadsheet_id": "a" * 30, "title": "秘密",
            "sheets": [{"name": "A", "sheet_id": 1, "formulas": [
                {"formula": '=IF(A1="A",\'顧客\'\'s\'!B1,1)', "count": 1, "ranges": ["C1"]},
                {"formula": '=IF(A1="秘密\\x,', "count": 1, "ranges": ["D1"]},
            ]}],
        }]}
        result = limited(document)
        formulas = result["spreadsheets"][0]["sheets"][0]["formulas"]
        self.assertEqual(formulas[0]["formula"], '=IF(A1="〈伏せ字〉",\'sheet_ref\'!B1,1)')
        self.assertEqual(formulas[1]["formula"], '=〈数式を非開示〉')
        self.assertNotIn("秘密", str(result))

    def test_imports_whole_sheet_ranges_and_gradient_constants(self):
        from benchmarks.structure_benchmark import ROOT_ID, CHILD_ID, SyntheticClient
        args = argparse.Namespace(spreadsheet_id=ROOT_ID, follow_id=[], header=[], chunk_rows=None,
                                  mask_ids=False, disclosure="limited", include_setting_values=False)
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
        sheet["conditional_formats"] = [{"ranges": ["'シート2'"], "gradient": {
            "maxpoint": {"type": "NUMBER", "value": "sensitive"}}}]
        result = limited(doc)
        self.assertNotIn("sensitive", str(result))
        self.assertEqual(result["spreadsheets"][0]["sheets"][0]["conditional_formats"][0]["ranges"], ["シート2"])

    def test_extract_applies_limited_disclosure_to_compact_v2_output(self):
        sid = "a" * 30
        extracted = {"spreadsheet_id": sid, "title": "秘密表", "named_ranges": [],
                     "sheets": [{"properties": {"title": "A", "sheetId": 91, "sheetType": "GRID",
                                                  "gridProperties": {"rowCount": 5, "columnCount": 3}},
                                 "grid_extraction": "metadata_only_data_source",
                                 "formulas": [{"formula": '=IF(A1="秘密",A2,0)', "count": 1,
                                               "ranges": ["A1"]}],
                                 "dependencies": [], "errors": [], "data_validations": [],
                                 "conditional_formats": [], "dynamic_references": [],
                                 "formula_analysis_issues": [], "setting_dependencies": []}]}

        class Progress:
            def close(self, _finished): pass

        args = argparse.Namespace(spreadsheet_id=sid, follow_id=[], header=[], mask_ids=True,
                                  disclosure="limited", include_setting_values=False)
        with patch.object(structure, "Progress", Progress), \
                patch.object(structure, "inspect_one", return_value=(extracted, set())):
            text, failed = structure.extract(object(), args)
        parsed = json.loads(text)
        self.assertEqual(failed, 0)
        self.assertNotIn("秘密", text)
        sheet = parsed["spreadsheets"][0]["sheets"][0]
        self.assertEqual(sheet["sheet_id"], 91)
        self.assertEqual(sheet["grid_extraction"], "metadata_only_data_source")
        self.assertIn('"〈伏せ字〉"', sheet["formulas"][0]["formula"])

if __name__ == "__main__":
    unittest.main()
