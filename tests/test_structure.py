import argparse
import io
import json
import sys
from unittest import mock
import unittest

from spsheet_get import structure as s
from spsheet_get import formula


class FakeHTTP:
    def __init__(self):
        self.calls = []

    def fetch_sheet_metadata(self, spreadsheet_id, params):
        self.calls.append(params)
        fields = params["fields"]
        if fields == s.META_FIELDS:
            return {"properties": {"title": "対象"}, "sheets": [{"properties": {"sheetId": 1, "title": "明細", "gridProperties": {"rowCount": 2, "columnCount": 2}}, "conditionalFormats": []}]}
        if fields == s.GRID_FIELDS:
            return {"sheets": [{"data": [{"rowData": [
                {"values": [{"userEnteredValue": {"formulaValue": "=B1+1"}, "effectiveValue": {"errorValue": {"type": "REF"}}}, {"dataValidation": {"condition": {"values": [{"userEnteredValue": "非公開"}]}}}]},
                {"values": [{"userEnteredValue": {"formulaValue": "=B2+1"}}, {"effectiveValue": {"errorValue": {"type": "N_A"}}}]},
            ]}]}]}
        if fields == s.HEADER_FIELDS:
            return {"sheets": [{"properties": {"title": "明細"}, "data": [{"startRow": 1, "rowData": [{"values": [{"effectiveValue": {"stringValue": "見出し"}}]}]}]}]}
        raise AssertionError(fields)


class GridResponseError(Exception):
    def __init__(self, status):
        self.response = type("Response", (), {"status_code": status})()
        super().__init__(str(status))


class GridHTTP:
    def __init__(self, row_count, fail_large_status=None, fail_chunk=None, title="明細"):
        self.row_count = row_count
        self.fail_large_status = fail_large_status
        self.fail_chunk = fail_chunk
        self.title = title
        self.calls = []
        self.failed_large_once = False

    def fetch_sheet_metadata(self, spreadsheet_id, params):
        self.calls.append(params)
        fields = params["fields"]
        if fields == s.META_FIELDS:
            return {"properties": {"title": "対象"}, "sheets": [{
                "properties": {"sheetId": 1, "title": self.title, "gridProperties": {"rowCount": self.row_count, "columnCount": 2}},
                "conditionalFormats": [],
            }]}
        if fields != s.GRID_FIELDS:
            raise AssertionError(fields)

        first, last = map(int, params["ranges"].split("!")[1].split(":"))
        width = last - first + 1
        if self.fail_large_status and width > s.DEFAULT_CHUNK_ROWS:
            raise GridResponseError(self.fail_large_status)
        if self.fail_chunk and (first, last) == self.fail_chunk:
            raise GridResponseError(503)

        row_data = []
        for row in range(first, last + 1):
            values = [{"userEnteredValue": {"formulaValue": "=1"}}]
            if row == 2:
                values.append({"effectiveValue": {"errorValue": {"type": "REF"}}})
            row_data.append({"values": values})
        return {"sheets": [{"data": [{"startRow": first - 1, "rowData": row_data}]}]}


def fake_client(http):
    return type("Client", (), {"http_client": http})()


class StructureTest(unittest.TestCase):
    def test_failure_summary_reports_only_numeric_http_status(self):
        error = GridResponseError(403)
        error.response.url = "https://example.invalid/private?token=secret"
        error.response.text = "sensitive API response body"
        self.assertEqual(s.failure_summary(error), "Extraction failed: GridResponseError (HTTP 403)")
        self.assertNotIn("secret", s.failure_summary(error))
        self.assertNotIn("sensitive", s.failure_summary(error))

        malformed = RuntimeError("private response body")
        malformed.code = "not a status"
        self.assertEqual(s.failure_summary(malformed), "Extraction failed: RuntimeError")

    def test_formula_only_fields_and_grouping(self):
        http = FakeHTTP()
        client = type("Client", (), {"http_client": http})()
        args = argparse.Namespace(chunk_rows=500, include_setting_values=False, header=[])
        result, _ = s.inspect_one(client, "abcdefghijklmnopqrstuv", args)
        group = result["sheets"][0]["formulas"][0]
        self.assertEqual(group["count"], 2)
        self.assertEqual(group["ranges"], ["A1:A2"])
        self.assertIn("非公開", str(result))
        self.assertTrue(all("formattedValue" not in c["fields"] for c in http.calls))
        self.assertIn("effectiveValue(errorValue(type))", http.calls[1]["fields"])
        self.assertNotIn("message", http.calls[1]["fields"])
        self.assertNotIn("numberValue", http.calls[1]["fields"])
        self.assertNotIn("stringValue", http.calls[1]["fields"])
        self.assertEqual(result["sheets"][0]["errors"], [{"type": "N_A", "count": 1, "ranges": ["B2"]}, {"type": "REF", "count": 1, "ranges": ["A1"]}])
        self.assertIn("userEnteredValue(formulaValue)", http.calls[1]["fields"])

    def test_open_ended_ranges_and_import_url(self):
        self.assertEqual(formula.normalize_formula("=SUM(A1:B)", 2, 3), formula.normalize_formula("=SUM(A2:B)", 3, 3))
        url = "https://docs.google.com/spreadsheets/d/abcdefghijklmnopqrstuvwxyz1234?x=1"
        self.assertEqual(formula.dependencies(f'=IMPORTRANGE("{url}","A1")')["imports"][0]["spreadsheet_id"], "abcdefghijklmnopqrstuvwxyz1234")
        self.assertEqual(formula.normalize_formula('=IF(A1="B2",LOG10(B1),0)', 1, 1), '=IF(R[0]C[0]="B2",LOG10(R[0]C[1]),0)')

    def test_explicit_formula_header(self):
        http = FakeHTTP()
        client = type("Client", (), {"http_client": http})()
        args = argparse.Namespace(chunk_rows=500, include_setting_values=False, header=["'明細'!A2:A2"])
        result, _ = s.inspect_one(client, "abcdefghijklmnopqrstuv", args)
        self.assertEqual(result["headers"], [{"sheet": "明細", "cell": "A2", "value": "見出し"}])
        self.assertIn("effectiveValue(stringValue)", http.calls[-1]["fields"])
        self.assertTrue(all("effectiveValue(stringValue)" not in call["fields"] for call in http.calls[:-1]))

    def test_broken_reference_not_sheet(self):
        self.assertEqual(formula.dependencies('=IFERROR(Sheet1!A1,#REF!)')["sheets"], ["Sheet1"])
        self.assertEqual(formula.dependencies("='#REF'!A1")["sheets"], ["#REF"])

    def test_main_writes_utf8_when_console_is_cp932(self):
        raw = io.BytesIO()
        output = io.TextIOWrapper(raw, encoding="cp932", write_through=True)
        client = type("Client", (), {"http_client": FakeHTTP()})()
        with mock.patch.object(sys, "stdout", output), mock.patch.object(sys, "argv", ["structure", "abcdefghijklmnopqrstuv"]), mock.patch.object(s.google, "reader", return_value=client):
            s.main()
        self.assertEqual(json.loads(raw.getvalue().decode("utf-8"))["spreadsheets"][0]["title"], "対象")

    def test_a_followed_spreadsheet_that_fails_is_recorded_and_warned_about(self):
        root, child = "abcdefghijklmnopqrstuv", "b" * 22

        def inspect(_client, spreadsheet_id, _args, _progress=None):
            if spreadsheet_id == child:
                raise RuntimeError("no access")
            return {"spreadsheet_id": root, "title": "対象", "sheets": []}, {child}

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(s, "inspect_one", side_effect=inspect), mock.patch.object(s.google, "reader"), \
                mock.patch.object(sys, "stdout", out), mock.patch.object(sys, "stderr", err):
            s.main([root, "--follow-id", child])  # exit code stays 0, so the warning is the signal
        self.assertEqual(json.loads(out.getvalue())["failed_imports"], [{"spreadsheet_id": child, "error": "RuntimeError"}])
        self.assertIn("could not be read", err.getvalue())

    def test_unparsed_formula_is_reported(self):
        sheet = {}
        with mock.patch.object(s, "dependencies", return_value={"sheets": [], "imports": [], "dynamic": False, "unparsed": True, "parse_warnings": ["unsupported_reference_syntax"]}):
            s.formula_groups(sheet, [(1, 1, "=X")])
        self.assertEqual(sheet["formula_analysis_issues"], [{"cell": "A1", "unparsed": True, "warnings": ["unsupported_reference_syntax"]}])

    def test_id_mask(self):
        sid = "abcdefghijklmnopqrstuv"
        result = {"spreadsheets": [{"spreadsheet_id": sid, "formula": '=IMPORTRANGE("https://docs.google.com/spreadsheets/d/' + sid + '","X!A1")'}], "unfollowed_import_ids": []}
        masked = str(s.mask_ids(result))
        self.assertNotIn(sid, masked)
        self.assertIn("<spreadsheet-1>", masked)

    def test_validation_condition_values_are_retained_by_default(self):
        http = FakeHTTP()
        original = http.fetch_sheet_metadata
        def fetch(spreadsheet_id, params):
            result = original(spreadsheet_id, params)
            if params["fields"] == s.GRID_FIELDS:
                result["sheets"][0]["data"][0]["rowData"][1]["values"].append(
                    {"dataValidation": {"condition": {"values": [{"userEnteredValue": "別の値"}]}}})
            return result
        http.fetch_sheet_metadata = fetch
        client = type("Client", (), {"http_client": http})()
        args = argparse.Namespace(chunk_rows=500, include_setting_values=False, header=[])
        result, _ = s.inspect_one(client, "abcdefghijklmnopqrstuv", args)
        self.assertEqual(len(result["sheets"][0]["data_validations"]), 2)
        self.assertIn("別の値", str(result))

    def test_conditional_format_literals_are_retained_by_default(self):
        http = FakeHTTP()
        original = http.fetch_sheet_metadata

        def fetch(spreadsheet_id, params):
            result = original(spreadsheet_id, params)
            if params["fields"] == s.META_FIELDS:
                result["sheets"][0]["conditionalFormats"] = [{
                    "ranges": [{"sheetId": 1, "startRowIndex": 0}],
                    "booleanRule": {"condition": {
                        "type": "TEXT_EQ",
                        "values": [{"userEnteredValue": "機密ではない条件値"}],
                    }},
                }]
            return result

        http.fetch_sheet_metadata = fetch
        client = type("Client", (), {"http_client": http})()
        args = argparse.Namespace(chunk_rows=500, include_setting_values=False, header=[])
        result, _ = s.inspect_one(client, "abcdefghijklmnopqrstuv", args)
        self.assertEqual(
            result["sheets"][0]["conditional_formats"][0]["booleanRule"]["condition"]["values"][0]["userEnteredValue"],
            "機密ではない条件値",
        )

    def test_setting_values_flag_still_controls_validation_help_text(self):
        rule = {"condition": {"values": [{"userEnteredValue": "候補"}]}, "inputMessage": "説明"}
        self.assertEqual(s.mask_settings(rule, False), {
            "condition": {"values": [{"userEnteredValue": "候補"}]}, "inputMessage": "<masked>"
        })
        self.assertEqual(s.mask_settings(rule, True), rule)

    def test_settings_formula_references_are_traversed(self):
        rules = {"booleanRule": {"condition": {"values": [{"userEnteredValue": "=Sheet2!A1"}, {"userEnteredValue": "private"}]}}}
        self.assertEqual(list(s.setting_formulas(rules)), ["=Sheet2!A1"])


class AdaptiveGridReadTest(unittest.TestCase):
    def args(self, chunk_rows=None):
        return argparse.Namespace(chunk_rows=chunk_rows, include_setting_values=False, header=[])

    def test_default_success_reads_each_sheet_in_one_grid_call_without_missing_cells(self):
        http = GridHTTP(1201)
        result, _ = s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
        grid_calls = [call for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual([call["ranges"] for call in grid_calls], ["'明細'!1:1201"])
        formulas = result["sheets"][0]["formulas"][0]
        self.assertEqual(formulas["count"], 1201)
        self.assertEqual(formulas["ranges"], ["A1:A1201"])
        self.assertEqual(result["sheets"][0]["errors"], [{"type": "REF", "count": 1, "ranges": ["B2"]}])

    def test_sheet_title_with_apostrophe_is_escaped_once(self):
        http = GridHTTP(2, title="O'Brien")
        s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'O''Brien'!1:2"])

    def test_503_retries_once_then_falls_back_and_keeps_all_rows(self):
        http = GridHTTP(1201, fail_large_status=503)
        result, _ = s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:1201", "'明細'!1:1201", "'明細'!1:500", "'明細'!501:1000", "'明細'!1001:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)
        self.assertEqual(result["sheets"][0]["errors"][0]["ranges"], ["B2"])

    def test_timeout_falls_back_without_repeating_the_large_request(self):
        class TimeoutHTTP(GridHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                if params["fields"] == s.GRID_FIELDS and params["ranges"] == "'明細'!1:1201":
                    self.calls.append(params)
                    raise TimeoutError("timed out")
                return super().fetch_sheet_metadata(spreadsheet_id, params)

        http = TimeoutHTTP(1201)
        result, _ = s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:1201", "'明細'!1:500", "'明細'!501:1000", "'明細'!1001:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)

    def test_504_falls_back_without_repeating_the_timed_out_request(self):
        http = GridHTTP(1201, fail_large_status=504)
        result, _ = s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:1201", "'明細'!1:500", "'明細'!501:1000", "'明細'!1001:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)

    def test_fallback_failure_is_not_hidden(self):
        http = GridHTTP(1201, fail_large_status=503, fail_chunk=(501, 1000))
        with self.assertRaises(GridResponseError) as raised:
            s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
        self.assertEqual(raised.exception.response.status_code, 503)
        self.assertEqual(
            [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS][-2:],
            ["'明細'!1:500", "'明細'!501:1000"],
        )

    def test_non_retryable_errors_do_not_split_or_retry(self):
        for status in (400, 401, 403, 429):
            with self.subTest(status=status):
                http = GridHTTP(1201, fail_large_status=status)
                with self.assertRaises(GridResponseError):
                    s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args())
                self.assertEqual(
                    len([call for call in http.calls if call["fields"] == s.GRID_FIELDS]), 1
                )

    def test_explicit_chunk_rows_are_used_from_the_first_request(self):
        http = GridHTTP(1201)
        result, _ = s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", self.args(400))
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:400", "'明細'!401:800", "'明細'!801:1200", "'明細'!1201:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)


if __name__ == "__main__":
    unittest.main()
