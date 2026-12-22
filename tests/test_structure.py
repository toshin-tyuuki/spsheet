import argparse
import io
import json
import sys
import unittest
from unittest import mock

import as_person  # noqa: F401
from spsheet_core.google import metadata_sheets
from spsheet_get import compact, formula, show
from spsheet_get import structure as s
from spsheet_get.grid_read import GridReadSpec, validate_grid_response


class MetadataIdentityTest(unittest.TestCase):
    def test_omitted_default_id_requires_exact_book_and_unique_sheet(self):
        book = "synthetic"
        props = {"title": "A", "sheetType": "GRID"}
        data = {"spreadsheetId": book, "sheets": [{"properties": props}]}
        normalized = metadata_sheets(data, book)
        self.assertEqual(normalized[0]["properties"]["sheetId"], 0)
        self.assertNotIn("sheetId", props)
        catalog = formula.workbook_catalog(data | {"sheets": normalized})
        self.assertEqual(catalog.sheets, (("A", 0),))
        validate_grid_response(
            GridReadSpec(book, 0, "A", (0, 0, 1, 1), ("formula",), "one"),
            {"spreadsheetId": book, "sheets": [{"properties": props, "data": [{}]}]},
        )
        with self.assertRaisesRegex(ValueError, "invalid grid response blocks"):
            validate_grid_response(GridReadSpec(book, 0, "A", (0, 0, 1, 1), ("formula",), "one"), data)
        with self.assertRaises(ValueError):
            validate_grid_response(GridReadSpec(book, 1, "A", (0, 0, 1, 1), ("formula",), "one"), data)
        with self.assertRaises(ValueError):
            metadata_sheets(data, "other")
        with self.assertRaises(ValueError):
            metadata_sheets({**data, "sheets": [*data["sheets"], {"properties": {"title": "B", "sheetId": 0}}]}, book)


class FakeHTTP:
    def __init__(self):
        self.calls = []
        self.header_response = None

    def fetch_sheet_metadata(self, spreadsheet_id, params):
        self.calls.append(params)
        fields = params["fields"]
        if fields == s.META_FIELDS:
            return {
                "spreadsheetId": spreadsheet_id,
                "properties": {"title": "対象"},
                "sheets": [
                    {
                        "properties": {
                            "sheetId": 1,
                            "title": "明細",
                            "sheetType": "GRID",
                            "gridProperties": {"rowCount": 2, "columnCount": 3},
                        },
                        "conditionalFormats": [],
                    }
                ],
            }
        if fields == s.GRID_FIELDS:
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [
                    {
                        "properties": {"sheetId": 1, "title": "明細", "sheetType": "GRID"},
                        "data": [
                            {
                                "rowData": [
                                    {
                                        "values": [
                                            {
                                                "userEnteredValue": {"formulaValue": "=B1+1"},
                                                "effectiveValue": {"errorValue": {"type": "REF"}},
                                            },
                                            {
                                                "dataValidation": {
                                                    "condition": {"values": [{"userEnteredValue": "非公開"}]}
                                                }
                                            },
                                        ]
                                    },
                                    {
                                        "values": [
                                            {"userEnteredValue": {"formulaValue": "=B2+1"}},
                                            {"effectiveValue": {"errorValue": {"type": "N_A"}}},
                                        ]
                                    },
                                ]
                            }
                        ],
                    }
                ],
            }
        if fields == s.HEADER_FIELDS:
            if self.header_response is not None:
                return self.header_response
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [
                    {
                        "properties": {"sheetId": 1, "title": "明細", "sheetType": "GRID"},
                        "data": [
                            {
                                "startRow": 1,
                                "startColumn": 0,
                                "rowData": [{"values": [{"effectiveValue": {"stringValue": "見出し"}}]}],
                            }
                        ],
                    }
                ],
            }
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
        self.response_sheet_id = 1

    def fetch_sheet_metadata(self, spreadsheet_id, params):
        self.calls.append(params)
        fields = params["fields"]
        if fields == s.META_FIELDS:
            return {
                "spreadsheetId": spreadsheet_id,
                "properties": {"title": "対象"},
                "sheets": [
                    {
                        "properties": {
                            "sheetId": 1,
                            "title": self.title,
                            "sheetType": "GRID",
                            "gridProperties": {"rowCount": self.row_count, "columnCount": 2},
                        },
                        "conditionalFormats": [],
                    }
                ],
            }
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
        return {
            "spreadsheetId": spreadsheet_id,
            "sheets": [
                {
                    "properties": {"sheetId": self.response_sheet_id, "title": self.title, "sheetType": "GRID"},
                    "data": [{"startRow": first - 1, "rowData": row_data}],
                }
            ],
        }


def fake_client(http):
    return type("Client", (), {"http_client": http})()


def inspect_book(http, **options):
    args = argparse.Namespace(**{"header": [], "chunk_rows": None, "include_setting_values": False, **options})
    return s.inspect_one(fake_client(http), "abcdefghijklmnopqrstuv", args)


class StructureTest(unittest.TestCase):
    def test_disclosure_in_saved_structure_is_the_actual_choice(self):
        from spsheet_get import check

        args = s.build_parser().parse_args(["abcdefghijklmnopqrstuv"])
        for level in ("limited", "full"):
            args.disclosure = level
            text, failed = s.extract(fake_client(FakeHTTP()), args)
            doc = json.loads(text)
            self.assertEqual(failed, 0)
            self.assertEqual(doc["disclosure"], level)
            self.assertFalse(check.reasons_not_default(doc))
            self.assertTrue(check.reasons_not_default(dict(doc, disclosure="private-canary")))

    def test_charts_and_banded_ranges_are_extracted(self):
        class HTTP(FakeHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                if params["fields"] == s.META_FIELDS:
                    assert "charts" in params["fields"] and "bandedRanges" in params["fields"]
                    return {
                        "spreadsheetId": spreadsheet_id,
                        "properties": {"title": "対象"},
                        "sheets": [
                            {
                                "properties": {
                                    "sheetId": 1,
                                    "title": "明細",
                                    "sheetType": "GRID",
                                    "gridProperties": {"rowCount": 2, "columnCount": 3},
                                },
                                "conditionalFormats": [],
                                "charts": [{"chartId": 7, "spec": {"title": "推移"}}],
                                "bandedRanges": [{"bandedRangeId": 42, "range": {"sheetId": 1}}],
                            }
                        ],
                    }
                return super().fetch_sheet_metadata(spreadsheet_id, params)

        book, _ = inspect_book(HTTP())
        sheet = book["sheets"][0]
        self.assertEqual(sheet["charts"][0]["chartId"], 7)
        self.assertEqual(sheet["banded_ranges"][0]["bandedRangeId"], 42)
        compacted = compact.to_v2({"spreadsheets": [book]})["spreadsheets"][0]["sheets"][0]
        self.assertEqual(compacted["charts"][0]["chart_id"], 7)
        self.assertEqual(compacted["charts"][0]["title"], "推移")
        self.assertEqual(compacted["banded_ranges"][0]["banded_range_id"], 42)

    def test_pivot_coverage_old_empty_and_unavailable(self):
        from spsheet_get import check, compact, redact, show

        book, _ = inspect_book(FakeHTTP())
        book.pop("_decimal_comma", None)
        doc = compact.to_v2({"spreadsheets": [book]})
        for output in (doc, redact.limited(doc)):
            sheet = output["spreadsheets"][0]["sheets"][0]
            self.assertEqual(sheet["pivot_tables"], [])
            self.assertFalse(check.reasons_not_default(output))

            def page(item):
                return show._page_sheet(output, item, sheet["name"], 0, 10, None, None, "pivot_tables")[1]

            self.assertEqual(page(sheet)["total"], 0)
            old = dict(sheet)
            del old["pivot_tables"]
            for status in ("complete", "metadata_only_object"):
                with self.assertRaisesRegex(ValueError, "未取得"):
                    page(dict(old, grid_extraction=status))

    def test_pivot_chunk_without_formats_and_future_enum(self):
        from spsheet_get import check, compact, pivot, redact

        class ChunkHTTP(GridHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                if params["fields"] == s.META_FIELDS:
                    return super().fetch_sheet_metadata(spreadsheet_id, params)
                if params["fields"] != s.GRID_FIELDS_NO_FORMAT:
                    raise AssertionError(params)
                data = super().fetch_sheet_metadata(spreadsheet_id, dict(params, fields=s.GRID_FIELDS))
                block = data["sheets"][0]["data"][0]
                if block["startRow"] == 2:
                    block["rowData"][0]["values"].append(
                        {
                            "pivotTable": {
                                "rows": [
                                    {
                                        "groupRule": {"dateTimeRule": {"type": "YEAR_MONTH"}},
                                        "valueBucket": {"valuesIndex": 0, "buckets": ["private"]},
                                    }
                                ],
                                "columns": [{"groupRule": {"histogramRule": {"interval": 2.5, "start": 918273}}}],
                                "filterSpecs": [
                                    {"filterCriteria": {"condition": {"type": "TEXT_EQ", "values": ["private"]}}}
                                ],
                                "values": [{"summarizeFunction": "private"}],
                            }
                        }
                    )
                return data

        book, _ = inspect_book(ChunkHTTP(4), chunk_rows=2, no_formats=True)
        book.pop("_decimal_comma", None)
        doc = compact.to_v2({"spreadsheets": [book]})
        for output in (doc, redact.limited(doc)):
            self.assertFalse(check.reasons_not_default(output))
            sheet = output["spreadsheets"][0]["sheets"][0]
            (item,) = sheet["pivot_tables"]
            self.assertEqual(item["cell"], "B3")
            self.assertEqual(item["values"], [{"summarizeFunction": "UNSUPPORTED"}])
            self.assertEqual(item["rows"][0]["valueBucket"], {"valuesIndex": 0})
            for token in ("YEAR_MONTH", "2.5", "TEXT_EQ"):
                self.assertIn(token, str(item))
            self.assertNotIn("private", str(output))
            self.assertNotIn("918273", str(output))
            self.assertTrue(sheet["formulas"])
        for malformed in (
            {"source": {"endRowIndex": 0}},
            {"rows": [{"sourceColumnOffset": True}]},
            {"values": [{"summarizeFunction": {}}]},
        ):
            with self.assertRaises(ValueError):
                pivot.project(malformed)

    def test_malformed_pivot_is_marked_without_failing_the_book(self):
        from spsheet_get import check, compact, redact

        class BadPivotHTTP(FakeHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                data = super().fetch_sheet_metadata(spreadsheet_id, params)
                if params["fields"] == s.GRID_FIELDS:
                    data["sheets"][0]["data"][0]["rowData"][1]["values"].append(
                        {
                            "pivotTable": {
                                "source": {"sheetId": 0, "startRowIndex": 5, "endRowIndex": 2},
                                "values": [{"summarizeFunction": "SUM", "name": "private-canary"}],
                            }
                        }
                    )
                return data

        book, _ = inspect_book(BadPivotHTTP())
        book.pop("_decimal_comma", None)
        doc = compact.to_v2({"spreadsheets": [book]})
        for output in (doc, redact.limited(doc)):
            self.assertFalse(check.reasons_not_default(output))
            sheet = output["spreadsheets"][0]["sheets"][0]
            self.assertEqual(sheet["pivot_tables"], [{"cell": "C2", "unsupported": True}])
            self.assertTrue(sheet["formulas"])
            self.assertNotIn("private-canary", str(output))

    def test_pivot_projection(self):
        from spsheet_get import check, compact, redact, show

        class PivotHTTP(FakeHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                data = super().fetch_sheet_metadata(spreadsheet_id, params)
                if params["fields"] == s.GRID_FIELDS:
                    data["sheets"][0]["data"][0]["rowData"][1]["values"].append(
                        {
                            "pivotTable": {
                                "source": {"sheetId": 0},
                                "rows": [{"sourceColumnOffset": 0}],
                                "values": [{"summarizeFunction": "SUM", "name": "private-canary"}],
                                "filterSpecs": [
                                    {"columnOffsetIndex": 2, "filterCriteria": {"visibleValues": ["private-canary"]}}
                                ],
                            }
                        }
                    )
                return data

        book, _ = inspect_book(PivotHTTP())
        book.pop("_decimal_comma", None)  # extract removes the internal locale marker
        doc = compact.to_v2({"spreadsheets": [book]})
        self.assertNotIn("private-canary", str(doc))
        for output in (doc, redact.limited(doc)):
            sheet = output["spreadsheets"][0]["sheets"][0]
            self.assertEqual(sheet["pivot_tables"][0]["cell"], "C2")
            self.assertIn("SUM", show.render_sheet(sheet))
            self.assertFalse(check.reasons_not_default(output))
        self.assertIn("pivotTable(", s.GRID_FIELDS_NO_FORMAT)
        doc["spreadsheets"][0]["sheets"][0]["pivot_tables"][0]["values"][0]["name"] = "private-canary"
        self.assertTrue(check.reasons_not_default(doc))
        self.assertNotIn("private-canary", str(redact.limited(doc)))

    def test_direct_formats_include_blanks_and_limit_custom_text(self):
        from spsheet_get import check, compact, redact, show

        fmt = {
            "textFormat": {"fontFamily": "Arial", "fontSize": 11, "bold": True},
            "backgroundColorStyle": {"themeColor": "ACCENT2"},
            "numberFormat": {"type": "NUMBER", "pattern": "private-canary"},
        }

        class Styled(FakeHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                data = super().fetch_sheet_metadata(spreadsheet_id, params)
                if params["fields"] == s.GRID_FIELDS:
                    for row in data["sheets"][0]["data"][0]["rowData"]:
                        row["values"].append({"userEnteredFormat": fmt})
                return data

        self.assertIn("userEnteredFormat", s.GRID_FIELDS)
        self.assertNotIn("effectiveFormat", s.GRID_FIELDS)
        self.assertNotIn("link", s.GRID_FIELDS)
        book, _ = inspect_book(Styled())
        doc = compact.to_v2({"spreadsheets": [book]})
        self.assertEqual(doc["spreadsheets"][0]["sheets"][0]["cell_formats"], [{"format": fmt, "ranges": ["C1:C2"]}])
        safe = redact.limited(doc)
        self.assertNotIn("private-canary", str(safe))
        self.assertFalse(check.reasons_not_default(safe))
        text = show.render_sheet(safe["spreadsheets"][0]["sheets"][0])
        for token in ("Arial", "bold", "ACCENT2", "C1:C2"):
            self.assertIn(token, text)

    def test_sheet_visibility_and_tab_color_are_extracted_and_rendered(self):
        props = {
            "sheetId": 10,
            "title": "明細",
            "sheetType": "GRID",
            "hidden": True,
            "tabColorStyle": {"rgbColor": {"red": 1, "green": 0, "blue": 0}},
        }
        sheet = compact._sheet_properties(props)
        self.assertTrue(sheet["hidden"])
        self.assertEqual(sheet["tab_color"], props["tabColorStyle"])
        text = show.render_sheet(sheet)
        self.assertIn("非表示", text)
        self.assertIn('"red":1', text)

    def test_validation_message_requires_explicit_full_projection(self):
        class HelpHTTP(FakeHTTP):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                self.fields = params["fields"]
                result = super().fetch_sheet_metadata(
                    spreadsheet_id,
                    dict(params, fields=self.fields.replace("dataValidation(inputMessage,", "dataValidation(")),
                )
                if "ranges" in params:
                    row = result["sheets"][0]["data"][0]["rowData"][0]
                    row["values"][1]["dataValidation"]["inputMessage"] = "private-canary"
                return result

        for mode, flag in (("limited", True), ("full", True), ("full", False)):
            http = HelpHTTP()
            book, _ = inspect_book(http, disclosure=mode, include_setting_values=flag)
            expected = mode == "full" and flag
            self.assertEqual("inputMessage" in http.fields, expected)
            self.assertEqual("private-canary" in str(book), expected)

    def test_grid_validator_rejects_out_of_range_and_multiple_blocks(self):
        spec = GridReadSpec("abcdefghijklmnopqrstuv", 1, "明細", (2, 0, 4, 2), ("formula",), "read-epoch")
        identity = {"sheetId": 1, "title": "明細", "sheetType": "GRID"}
        with self.assertRaisesRegex(ValueError, "outside request"):
            validate_grid_response(
                spec,
                {
                    "spreadsheetId": spec.book_id,
                    "sheets": [{"properties": identity, "data": [{"startRow": 1, "rowData": [{"values": [{}]}]}]}],
                },
            )
        with self.assertRaisesRegex(ValueError, "invalid grid response blocks"):
            validate_grid_response(
                spec,
                {
                    "spreadsheetId": spec.book_id,
                    "sheets": [
                        {
                            "properties": identity,
                            "data": [
                                {"startRow": 2, "rowData": [{"values": [{}]}]},
                                {"startRow": 2, "rowData": [{"values": [{}]}]},
                            ],
                        }
                    ],
                },
            )

    def test_grid_validator_checks_book_sheet_types_and_requested_origin(self):
        spec = GridReadSpec("abcdefghijklmnopqrstuv", 1, "明細", (2, 0, 4, 2), ("formula",), "read-epoch")
        payload = {
            "spreadsheetId": spec.book_id,
            "sheets": [
                {
                    "properties": {"sheetId": 1, "title": "明細", "sheetType": "GRID"},
                    "data": [{"startRow": 2, "rowData": [{"values": [{}]}]}],
                }
            ],
        }
        self.assertIs(validate_grid_response(spec, payload), payload)
        with self.assertRaisesRegex(ValueError, "book does not match"):
            validate_grid_response(spec, {**payload, "spreadsheetId": "another-book"})
        wrong_id = {
            **payload,
            "sheets": [{**payload["sheets"][0], "properties": {"sheetId": True, "title": "明細", "sheetType": "GRID"}}],
        }
        with self.assertRaisesRegex(ValueError, "identity does not match"):
            validate_grid_response(spec, wrong_id)
        wrong_origin = {
            **payload,
            "sheets": [{**payload["sheets"][0], "data": [{"startRow": 3, "rowData": [{"values": [{}]}]}]}],
        }
        with self.assertRaisesRegex(ValueError, "outside request"):
            validate_grid_response(spec, wrong_origin)

    def test_non_grid_and_unknown_sheet_types_remain_metadata_only(self):
        for sheet_type, expected in (
            ("OBJECT", "metadata_only_object"),
            ("DATA_SOURCE", "metadata_only_data_source"),
            ("FUTURE_TYPE", "metadata_only_unknown_type"),
            (None, "metadata_only_missing_type"),
        ):

            class MetadataHTTP:
                def fetch_sheet_metadata(self, spreadsheet_id, params):
                    if params["fields"] != s.META_FIELDS:
                        raise AssertionError("metadata-only sheet must not issue grid GET")
                    props = {"sheetId": 7, "title": "対象"}
                    if sheet_type is not None:
                        props["sheetType"] = sheet_type
                    return {"spreadsheetId": spreadsheet_id, "sheets": [{"properties": props}]}

            result, _ = inspect_book(MetadataHTTP())
            self.assertEqual(result["sheets"][0]["grid_extraction"], expected)
            self.assertNotIn("pivot_tables", result["sheets"][0])

    def test_grid_response_with_different_sheet_id_is_rejected(self):
        http = GridHTTP(2)
        http.response_sheet_id = 2
        with self.assertRaisesRegex(ValueError, "identity does not match"):
            inspect_book(http)

    def test_failure_summary_reports_only_numeric_http_status(self):
        error = GridResponseError(403)
        error.response.url = "https://example.invalid/private?token=secret"
        error.response.text = "sensitive API response body"
        self.assertEqual(s.failure_summary(error), "Extraction failed (HTTP 403)")
        self.assertNotIn("secret", s.failure_summary(error))
        self.assertNotIn("sensitive", s.failure_summary(error))

        malformed = RuntimeError("private response body")
        malformed.code = "not a status"
        self.assertEqual(s.failure_summary(malformed), "Extraction failed")
        canary = type("PrivateCanary", (ValueError,), {})("private-canary")
        self.assertEqual(s.failure_summary(canary), "Extraction failed")
        self.assertNotIn("canary", s.describe_error(canary).lower())

    def test_formula_only_fields_and_grouping(self):
        http = FakeHTTP()
        result, _ = inspect_book(http, chunk_rows=500)
        group = result["sheets"][0]["formulas"][0]
        self.assertEqual(group["count"], 2)
        self.assertEqual(group["ranges"], ["A1:A2"])
        self.assertIn("非公開", str(result))
        self.assertTrue(all("formattedValue" not in c["fields"] for c in http.calls))
        self.assertIn("effectiveValue(errorValue(type))", http.calls[1]["fields"])
        self.assertNotIn("message", http.calls[1]["fields"])
        self.assertNotIn("numberValue", http.calls[1]["fields"])
        self.assertNotIn("stringValue", http.calls[1]["fields"])
        self.assertEqual(
            result["sheets"][0]["errors"],
            [{"type": "N_A", "count": 1, "ranges": ["B2"]}, {"type": "REF", "count": 1, "ranges": ["A1"]}],
        )
        self.assertIn("userEnteredValue(formulaValue)", http.calls[1]["fields"])

    def test_unresolved_names_and_functions_are_not_grouped(self):
        result = {}
        s.formula_groups(
            result,
            [(1, 1, "=LocalName"), (2, 1, "=LocalName"), (3, 1, "=CustomFunction(A1)"), (4, 1, "=CustomFunction(A1)")],
        )
        self.assertEqual([item["ranges"] for item in result["formulas"]], [["A1"], ["A2"], ["A3"], ["A4"]])

    def test_open_ended_ranges_and_import_url(self):
        self.assertEqual(formula.normalize_formula("=SUM(A1:B)", 2, 3), formula.normalize_formula("=SUM(A2:B)", 3, 3))
        url = "https://docs.google.com/spreadsheets/d/abcdefghijklmnopqrstuvwxyz1234?x=1"
        self.assertEqual(
            formula.dependencies(f'=IMPORTRANGE("{url}","A1")')["imports"][0]["spreadsheet_id"],
            "abcdefghijklmnopqrstuvwxyz1234",
        )
        self.assertEqual(
            formula.normalize_formula('=IF(A1="B2",LOG10(B1),0)', 1, 1), '=IF(R[0]C[0]="B2",LOG10(R[0]C[1]),0)'
        )

    def test_explicit_formula_header(self):
        http = FakeHTTP()
        result, _ = inspect_book(http, chunk_rows=500, header=["'明細'!A2:A2"])
        self.assertEqual(result["headers"], [{"sheet": "明細", "cell": "A2", "value": "見出し"}])
        self.assertIn("effectiveValue(stringValue)", http.calls[-1]["fields"])
        self.assertTrue(all("effectiveValue(stringValue)" not in call["fields"] for call in http.calls[:-1]))

    def test_explicit_header_accepts_sheet_id_and_quotes_the_canonical_title(self):
        http = FakeHTTP()
        result, _ = inspect_book(http, chunk_rows=500, header=["sheet_id:1!A2:A2"])
        self.assertEqual(result["headers"], [{"sheet": "明細", "cell": "A2", "value": "見出し"}])
        self.assertEqual(http.calls[-1]["ranges"], "'明細'!A2:A2")
        # An unknown sheet_id is reported the same way as an unknown title.
        with self.assertRaises(ValueError):
            inspect_book(http, chunk_rows=500, header=["sheet_id:99!A2:A2"])

    def test_explicit_header_rejects_replaced_tab_or_shifted_range(self):
        for changes in (
            {"spreadsheetId": "z" * 24},
            {"properties": {"sheetId": 9, "title": "明細", "sheetType": "GRID"}},
            {"properties": {"sheetId": 1, "title": "別の同名タブ", "sheetType": "GRID"}},
            {"properties": {"sheetId": 1, "title": "明細", "sheetType": "OBJECT"}},
            {"shift": True},
        ):
            http = FakeHTTP()
            base = http.fetch_sheet_metadata("abcdefghijklmnopqrstuv", {"fields": s.HEADER_FIELDS})
            if "spreadsheetId" in changes:
                base["spreadsheetId"] = changes["spreadsheetId"]
            elif "properties" in changes:
                base["sheets"][0]["properties"] = changes["properties"]
            if changes.get("shift"):
                base["sheets"][0]["data"][0]["startRow"] = 2
            http.header_response = base
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                inspect_book(http, chunk_rows=500, header=["'明細'!A2:A2"])

    def test_broken_reference_not_sheet(self):
        self.assertEqual(formula.dependencies("=IFERROR(Sheet1!A1,#REF!)")["sheets"], ["Sheet1"])
        self.assertEqual(formula.dependencies("='#REF'!A1")["sheets"], ["#REF"])

    def test_main_writes_utf8_when_console_is_cp932(self):
        raw = io.BytesIO()
        output = io.TextIOWrapper(raw, encoding="cp932", write_through=True)
        client = fake_client(FakeHTTP())
        with (
            mock.patch.object(sys, "stdout", output),
            mock.patch.object(sys, "argv", ["structure", "abcdefghijklmnopqrstuv"]),
            mock.patch.object(s.google, "reader", return_value=client),
        ):
            s.main()
        self.assertEqual(json.loads(raw.getvalue().decode("utf-8"))["spreadsheets"][0]["title"], "対象")

    def test_a_followed_spreadsheet_that_fails_is_recorded_and_warned_about(self):
        root, child = "abcdefghijklmnopqrstuv", "b" * 22

        def inspect(_client, spreadsheet_id, _args, _progress=None):
            if spreadsheet_id == child:
                raise RuntimeError("no access")
            return {"spreadsheet_id": root, "title": "対象", "sheets": []}, {child}

        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(s, "inspect_one", side_effect=inspect),
            mock.patch.object(s.google, "reader"),
            mock.patch.object(sys, "stdout", out),
            mock.patch.object(sys, "stderr", err),
        ):
            s.main([root, "--follow-id", child])  # exit code stays 0, so the warning is the signal
        self.assertEqual(
            json.loads(out.getvalue())["failed_imports"], [{"spreadsheet_id": child, "error": "unavailable"}]
        )
        self.assertIn("取得できませんでした", err.getvalue())

    def test_unparsed_formula_is_reported(self):
        sheet = {}
        s.formula_groups(sheet, [(1, 1, "=R1C1")])
        self.assertEqual(
            sheet["formula_analysis_issues"],
            [
                {
                    "cell": "A1",
                    "unparsed": True,
                    "warnings": ["unsupported_reference_syntax"],
                    "resolution": "Unresolved",
                    "classification": "unsupported",
                }
            ],
        )

    def test_id_mask(self):
        sid = "abcdefghijklmnopqrstuv"
        result = {
            "spreadsheets": [
                {
                    "spreadsheet_id": sid,
                    "formula": '=IMPORTRANGE("https://docs.google.com/spreadsheets/d/' + sid + '","X!A1")',
                }
            ],
            "unfollowed_import_ids": [],
        }
        masked = str(s.mask_ids(result))
        self.assertNotIn(sid, masked)
        self.assertIn("<spreadsheet-1>", masked)

    def test_id_mask_handles_overlapping_prefixes_and_none(self):
        short_id = "1234567890abcdefghij"
        long_id = short_id + "XYZ999"
        result = {
            "spreadsheets": [
                {"spreadsheet_id": short_id, "formula": f'=IMPORTRANGE("{long_id}","A1")'},
                {"spreadsheet_id": None},
            ],
            "unfollowed_import_ids": [long_id, None],
            "failed_imports": [{"spreadsheet_id": long_id, "error": "secret-detail"}],
        }
        masked = s.mask_ids(result)
        self.assertEqual(masked["spreadsheets"][0]["formula"], '=IMPORTRANGE("<spreadsheet-2>","A1")')
        self.assertEqual(masked["unfollowed_import_ids"][0], "<spreadsheet-2>")
        from spsheet_get import redact

        limited_doc = redact.limited(
            {
                "spreadsheets": [{"spreadsheet_id": short_id, "sheets": []}],
                "failed_imports": [{"spreadsheet_id": long_id, "error": "secret-detail"}],
            }
        )
        self.assertEqual(limited_doc["failed_imports"], [{"spreadsheet_id": "<spreadsheet-2>", "error": "unavailable"}])

    def test_validation_condition_values_are_retained_by_default(self):
        http = FakeHTTP()
        original = http.fetch_sheet_metadata

        def fetch(spreadsheet_id, params):
            result = original(spreadsheet_id, params)
            if params["fields"] == s.GRID_FIELDS:
                result["sheets"][0]["data"][0]["rowData"][1]["values"].append(
                    {"dataValidation": {"condition": {"values": [{"userEnteredValue": "別の値"}]}}}
                )
            return result

        http.fetch_sheet_metadata = fetch
        result, _ = inspect_book(http, chunk_rows=500)
        self.assertEqual(len(result["sheets"][0]["data_validations"]), 2)
        self.assertIn("別の値", str(result))

    def test_conditional_format_literals_are_retained_by_default(self):
        http = FakeHTTP()
        original = http.fetch_sheet_metadata

        def fetch(spreadsheet_id, params):
            result = original(spreadsheet_id, params)
            if params["fields"] == s.META_FIELDS:
                result["sheets"][0]["conditionalFormats"] = [
                    {
                        "ranges": [{"sheetId": 1, "startRowIndex": 0}],
                        "booleanRule": {
                            "condition": {
                                "type": "TEXT_EQ",
                                "values": [{"userEnteredValue": "機密ではない条件値"}],
                            }
                        },
                    }
                ]
            return result

        http.fetch_sheet_metadata = fetch
        result, _ = inspect_book(http, chunk_rows=500)
        self.assertEqual(
            result["sheets"][0]["conditional_formats"][0]["booleanRule"]["condition"]["values"][0]["userEnteredValue"],
            "機密ではない条件値",
        )

    def test_setting_values_flag_still_controls_validation_help_text(self):
        rule = {"condition": {"values": [{"userEnteredValue": "候補"}]}, "inputMessage": "説明"}
        self.assertEqual(
            s.mask_settings(rule, False),
            {"condition": {"values": [{"userEnteredValue": "候補"}]}, "inputMessage": "<masked>"},
        )
        self.assertEqual(s.mask_settings(rule, True), rule)

    def test_settings_formula_references_are_traversed(self):
        rules = {
            "booleanRule": {
                "condition": {"values": [{"userEnteredValue": "=Sheet2!A1"}, {"userEnteredValue": "private"}]}
            }
        }
        self.assertEqual(list(s.setting_formulas(rules)), ["=Sheet2!A1"])

    def test_color_scale_point_formulas_are_settings_formulas(self):
        points = {name: {"type": "NUMBER", "value": f"={name}!A1"} for name in compact.GRADIENT_POINTS}
        raw = {"gradientRule": points, "other": {"value": "=Sheet9!A1"}}
        expected = [f"={name}!A1" for name in compact.GRADIENT_POINTS]
        self.assertEqual(list(s.setting_formulas(raw)), expected)
        self.assertEqual(list(s.setting_formulas([compact._conditional_format(raw, {})])), expected)


class AdaptiveGridReadTest(unittest.TestCase):
    def test_default_success_reads_each_sheet_in_one_grid_call_without_missing_cells(self):
        http = GridHTTP(1201)
        result, _ = inspect_book(http)
        grid_calls = [call for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual([call["ranges"] for call in grid_calls], ["'明細'!1:1201"])
        formulas = result["sheets"][0]["formulas"][0]
        self.assertEqual(formulas["count"], 1201)
        self.assertEqual(formulas["ranges"], ["A1:A1201"])
        self.assertEqual(result["sheets"][0]["errors"], [{"type": "REF", "count": 1, "ranges": ["B2"]}])

    def test_sheet_title_with_apostrophe_is_escaped_once(self):
        http = GridHTTP(2, title="O'Brien")
        inspect_book(http)
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'O''Brien'!1:2"])

    def test_503_retries_once_then_falls_back_and_keeps_all_rows(self):
        http = GridHTTP(1201, fail_large_status=503)
        result, _ = inspect_book(http)
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(
            ranges, ["'明細'!1:1201", "'明細'!1:1201", "'明細'!1:500", "'明細'!501:1000", "'明細'!1001:1201"]
        )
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
        result, _ = inspect_book(http)
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:1201", "'明細'!1:500", "'明細'!501:1000", "'明細'!1001:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)

    def test_504_falls_back_without_repeating_the_timed_out_request(self):
        http = GridHTTP(1201, fail_large_status=504)
        result, _ = inspect_book(http)
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:1201", "'明細'!1:500", "'明細'!501:1000", "'明細'!1001:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)

    def test_fallback_failure_is_not_hidden(self):
        http = GridHTTP(1201, fail_large_status=503, fail_chunk=(501, 1000))
        with self.assertRaises(GridResponseError) as raised:
            inspect_book(http)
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
                    inspect_book(http)
                self.assertEqual(len([call for call in http.calls if call["fields"] == s.GRID_FIELDS]), 1)

    def test_explicit_chunk_rows_are_used_from_the_first_request(self):
        http = GridHTTP(1201)
        result, _ = inspect_book(http, chunk_rows=400)
        ranges = [call["ranges"] for call in http.calls if call["fields"] == s.GRID_FIELDS]
        self.assertEqual(ranges, ["'明細'!1:400", "'明細'!401:800", "'明細'!801:1200", "'明細'!1201:1201"])
        self.assertEqual(result["sheets"][0]["formulas"][0]["count"], 1201)


if __name__ == "__main__":
    unittest.main()
