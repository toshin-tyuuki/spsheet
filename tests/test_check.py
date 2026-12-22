import argparse
import copy
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from spsheet_get import check, compact, redact, review_output, structure
from test_review_output import real_structure_output


def run_check(document=None, raw=None):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "x.json"
        if raw is not None:
            path.write_bytes(raw)
        else:
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = check.main([str(path)])
    return code, out.getvalue(), err.getvalue()


def compact_overview_with_extra(document):
    converted = compact.to_v2(copy.deepcopy(document))
    converted["spreadsheets"][0]["overview"][0]["note"] = "x"
    return converted


def generated_documents():
    """Both disclosure levels of one workbook that has every section, made by the real generators."""
    area = {"sheetId": 1, "startRowIndex": 0, "endRowIndex": 2, "startColumnIndex": 0, "endColumnIndex": 2}
    open_area = {"sheetId": 1, "startRowIndex": 1}
    color = {"themeColor": "ACCENT1"}
    rgb = {"red": 1, "green": 0.5}
    fmt = {
        "backgroundColor": rgb,
        "backgroundColorStyle": {"rgbColor": rgb},
        "borders": {"top": {"style": "SOLID", "width": 1, "color": rgb, "colorStyle": color}},
        "horizontalAlignment": "LEFT",
        "verticalAlignment": "TOP",
        "wrapStrategy": "WRAP",
        "textDirection": "LEFT_TO_RIGHT",
        "textRotation": {"angle": 45},
        "padding": {"top": 1, "left": 2},
        "numberFormat": {"type": "NUMBER", "pattern": "0"},
        "textFormat": {"fontFamily": "Arial", "fontSize": 10, "bold": True, "foregroundColorStyle": color},
    }
    values = [{"userEnteredValue": "=B1"}, {"relativeDate": "TODAY"}]
    specs = {
        "range": area,
        "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}],
        "filterSpecs": [{"columnIndex": 0, "filterCriteria": {"condition": {"type": "NOT_BLANK"}}}],
    }
    properties = {
        "sheetId": 1,
        "title": "明細",
        "sheetType": "GRID",
        "hidden": True,
        "rightToLeft": True,
        "tabColorStyle": color,
        "gridProperties": {
            "rowCount": 3,
            "columnCount": 3,
            "frozenRowCount": 1,
            "frozenColumnCount": 1,
            "hideGridlines": True,
        },
    }
    info = {
        "properties": properties,
        "merges": [area, open_area],
        "protectedRanges": [
            {
                "protectedRangeId": 1,
                "range": area,
                "namedRangeId": "n1",
                "warningOnly": True,
                "requestingUserCanEdit": True,
                "unprotectedRanges": [open_area],
            }
        ],
        "basicFilter": specs,
        "filterViews": [{"filterViewId": 2, "title": "表示", "namedRangeId": "n1", **specs}],
        "tables": [
            {
                "tableId": "t1",
                "name": "表",
                "range": area,
                "rowsProperties": {"headerColorStyle": color},
                "columnProperties": [{"columnIndex": 0, "columnName": "列", "columnType": "TEXT"}],
            }
        ],
        "rowGroups": [{"range": {"startIndex": 0, "endIndex": 1}, "depth": 1, "collapsed": True}],
        "columnGroups": [{"range": {"startIndex": 0, "endIndex": 1}, "depth": 1}],
        "charts": [
            {
                "chartId": 3,
                "spec": {
                    "title": "題",
                    "subtitle": "副題",
                    "basicChart": {
                        "chartType": "COLUMN",
                        "legendPosition": "BOTTOM_LEGEND",
                        "domains": [{"axisTitle": "横", "domain": {"sourceRange": {"sources": [area]}}}],
                        "series": [{"axisTitle": "縦", "series": {"sourceRange": {"sources": [open_area]}}}],
                    },
                },
                "position": {"overlayPosition": {"anchorCell": {"sheetId": 1}}},
            }
        ],
        "bandedRanges": [
            {"bandedRangeId": 4, "range": area, "rowProperties": {"headerColor": rgb, "headerColorStyle": color}}
        ],
        "conditionalFormats": [
            {
                "ranges": [area, open_area],
                "booleanRule": {"condition": {"type": "CUSTOM_FORMULA", "values": values}, "format": fmt},
            },
            {
                "ranges": [area],
                "gradientRule": {
                    "minpoint": {"type": "MIN", "color": rgb, "colorStyle": color},
                    "maxpoint": {"type": "NUMBER", "value": "='明細'!A1", "colorStyle": color},
                },
            },
        ],
    }
    cell = {
        "userEnteredValue": {"formulaValue": '=IMPORTRANGE(A1,"x")+INDIRECT(B1)+unknown_name'},
        "effectiveValue": {"errorValue": {"type": "REF"}},
        "userEnteredFormat": fmt,
        "dataValidation": {
            "condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "=A1"}]},
            "strict": True,
            "showCustomUi": True,
            "inputMessage": "説明",
        },
        "pivotTable": {"source": area},
    }
    dimension = {"pixelSize": 100, "hiddenByUser": True, "hiddenByFilter": True}
    meta = {
        "spreadsheetId": "abcdefghijklmnopqrstuvwxyz",
        "properties": {
            "title": "台帳",
            "locale": "ja_JP",
            "timeZone": "Asia/Tokyo",
            "autoRecalc": "ON_CHANGE",
            "defaultFormat": fmt,
            "spreadsheetTheme": {"primaryFontFamily": "Arial", "themeColors": [{"colorType": "TEXT", "color": color}]},
        },
        "namedRanges": [{"namedRangeId": "n1", "name": "範囲名", "range": area}],
        "sheets": [info],
    }
    grid = {
        "spreadsheetId": meta["spreadsheetId"],
        "sheets": [
            {
                "properties": {"sheetId": 1, "title": "明細", "sheetType": "GRID"},
                "data": [{"rowData": [{"values": [cell]}], "rowMetadata": [dimension], "columnMetadata": [dimension]}],
            }
        ],
    }

    class HTTP:
        def fetch_sheet_metadata(self, spreadsheet_id, params):
            return copy.deepcopy(meta if params["fields"] == structure.META_FIELDS else grid)

    client = type("Client", (), {"http_client": HTTP()})()
    args = argparse.Namespace(chunk_rows=None, include_setting_values=False, header=[])
    book, imports = structure.inspect_one(client, meta["spreadsheetId"], args)
    book.pop("_decimal_comma", None)
    full = compact.to_v2({"spreadsheets": [book], "unfollowed_import_ids": sorted(imports)})
    # What only scoped or non-grid reads add, and what a range A1 cannot express looks like.
    sheet = full["spreadsheets"][0]["sheets"][0]
    sheet |= {"format_ranges": ["A1:B2"], "type": "OBJECT"}
    sheet["errors"][0] |= {"ranges_omitted": 1, "by_column": {"A": 2}}
    return {"full": full, "limited": redact.limited(full)}


def _fields_tree(text):
    """A Sheets fields selector as [(name, children)]."""
    stack = [[]]
    for name, mark in re.findall(r"(\w*)([(),]|$)", text):
        if name:
            stack[-1].append((name, []))
        if mark == "(":
            stack.append(stack[-1][-1][1])
        elif mark == ")":
            stack.pop()
    return stack[0]


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.document = real_structure_output()

    def test_default_output_passes(self):
        code, out, err = run_check(self.document)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("既定出力:"))

    def test_each_wider_disclosure_is_rejected_with_its_reason(self):
        with_headers = copy.deepcopy(self.document)
        with_headers["spreadsheets"][0]["headers"] = []
        with_cells = copy.deepcopy(self.document)
        with_cells["reviewed_cells"] = []
        followed = copy.deepcopy(self.document)
        followed["spreadsheets"].append(copy.deepcopy(followed["spreadsheets"][0]))
        failed = copy.deepcopy(self.document)
        failed["failed_imports"] = [{"spreadsheet_id": "x", "error": "APIError"}]
        unknown = copy.deepcopy(self.document)
        unknown["spreadsheets"][0]["sheets"][0]["cell_values"] = [["山田"]]
        cases = [
            ("見出し", with_headers),
            ("承認済みセル", with_cells),
            ("複数の文書", followed),
            ("複数の文書", failed),
            ("知らない項目", unknown),
        ]
        for reason, document in cases:
            with self.subTest(reason=reason):
                code, out, err = run_check(document)
                self.assertEqual((code, err), (1, ""))
                self.assertIn(reason, out)

    def test_extra_keys_inside_items_are_not_default(self):
        sheet = lambda document: document["spreadsheets"][0]["sheets"][0]
        formulas = copy.deepcopy(self.document)
        sheet(formulas)["formulas"][0]["sample_value"] = "山田太郎"
        errors = copy.deepcopy(self.document)
        sheet(errors)["errors"] = [{"type": "N_A", "count": 1, "ranges": ["A1"], "cell_text": "x"}]
        overview = compact_overview_with_extra(self.document)
        for name, document in (("formulas", formulas), ("errors", errors), ("overview", overview)):
            with self.subTest(name=name):
                code, out, _ = run_check(document)
                self.assertEqual(code, 1)
                self.assertIn("知らない項目", out)
                self.assertNotIn("山田", out)

    def test_wrongly_typed_containers_and_unknown_values_are_not_default(self):
        def edited(change):
            document = copy.deepcopy(self.document)
            change(document)
            return document

        cases = {
            "spreadsheet is not an object": edited(lambda d: d.__setitem__("spreadsheets", ["山田"])),
            "sheets is not a list": edited(lambda d: d["spreadsheets"][0].__setitem__("sheets", "山田")),
            "sheet is not an object": edited(lambda d: d["spreadsheets"][0]["sheets"].append("山田")),
            "named range has an extra key": edited(
                lambda d: d["spreadsheets"][0].__setitem__(
                    "named_ranges", [{"name": "n", "range": {}, "extra": "山田"}]
                )
            ),
            "named range is not an object": edited(
                lambda d: d["spreadsheets"][0].__setitem__("named_ranges", ["山田"])
            ),
            "item section is a string": edited(
                lambda d: d["spreadsheets"][0]["sheets"][0].__setitem__("formulas", "山田")
            ),
        }
        for name, document in cases.items():
            with self.subTest(name=name):
                code, out, err = run_check(document)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("知らない項目", out)
                self.assertNotIn("山田", out)

    def test_a_section_that_is_not_a_list_is_rejected_in_one_line(self):
        for value in (None, 42, {"山田": 1}):
            for section in ("sheets", *review_output.LIST_SECTIONS):
                with self.subTest(section=section, value=value):
                    document = copy.deepcopy(self.document)
                    book = document["spreadsheets"][0]
                    (book if section == "sheets" else book["sheets"][0])[section] = value
                    code, out, err = run_check(document)
                    self.assertEqual((code, err, out.count("\n")), (1, "", 1))
                    self.assertIn("知らない項目", out)
                    self.assertNotIn("山田", out)

    def test_a_rule_without_its_condition_is_not_default(self):
        """The API always gives a condition; anything else is passed on as it is and refused here."""
        titles = {0: "明細"}
        rules = {
            "data_validations": [compact._validation({"rule": {"strict": True}, "ranges": ["A1"]})],
            "conditional_formats": [compact._conditional_format({"booleanRule": {"format": {}}, "ranges": []}, titles)],
        }
        for section, value in rules.items():
            with self.subTest(section):
                document = copy.deepcopy(self.document)
                document["spreadsheets"][0]["sheets"][0][section] = value
                self.assertEqual(run_check(document)[0], 1)

    def test_unknown_or_mistyped_content_at_any_depth_is_not_default(self):
        extra = {"unexpected": "山田"}
        cases = {
            "data_validations": [extra],
            "conditional_formats": [extra],
            "cell_formats": [extra],
            "protected_ranges": [extra],
            "filter_views": [extra],
            "tables": [{"column_properties": [extra]}],
            "charts": [{"sources": [extra]}],
            "banded_ranges": [{"row_properties": {"headerColorStyle": {"rgbColor": extra}}}],
            "row_groups": [extra],
            "column_metadata": {"pixel_sizes": [extra]},
            "basic_filter": {"filter_specs": [extra]},
            "setting_dependencies": [{"location": extra}],
            "merges": [extra],
            "dynamic_references": [extra],
            "extra_properties": extra,
        }
        not_objects = ("data_validations", "conditional_formats", "cell_formats", "protected_ranges", "charts")
        documents = {name: {name: value} for name, value in cases.items()}
        documents |= {f"{name} item is text": {name: ["山田"]} for name in not_objects}
        documents["rule format"] = {"cell_formats": [{"format": {"textFormat": {"link": {"uri": "山田"}}}}]}
        documents["condition value"] = {"data_validations": [{"values": [extra]}]}
        documents["formula is not text"] = {"formulas": [{"formula": ["山田"]}]}
        for name, sections in documents.items():
            with self.subTest(name=name):
                document = copy.deepcopy(self.document)
                document["spreadsheets"][0]["sheets"][0].update(sections)
                code, out, err = run_check(document)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("知らない項目", out)
                self.assertNotIn("山田", out)
        document = copy.deepcopy(self.document)
        document["spreadsheets"][0]["theme"] = {"themeColors": [extra]}
        self.assertEqual(run_check(document)[0], 1)

    def test_everything_the_generators_emit_is_in_the_shape_table(self):
        """A key added by structure.py, compact.py or redact.py must be added to the table, and the reverse."""
        documents = generated_documents()
        for level, document in documents.items():
            with self.subTest(level=level):
                self.assertEqual(review_output.collect(document).unknown, [])
                self.assertEqual(check.reasons_not_default(document), [])
        seen = set()
        for document in documents.values():
            for sheet in document["spreadsheets"][0]["sheets"]:
                seen.update(sheet)
        self.assertEqual(set(review_output.SHEET) - seen, set())

    def test_every_requested_format_field_is_in_the_shape_table(self):
        def names(spec):
            return {key: names(value) for key, value in spec.items()} if isinstance(spec, dict) else {}

        def covered(tree, spec, path):
            for key, children in tree:
                self.assertIn(key, spec, path)
                covered(children, spec[key], f"{path}.{key}")

        fields = _fields_tree(structure._FORMAT_FIELDS_PART)
        self.assertEqual(fields[0][0], "userEnteredFormat")
        covered(fields[0][1], names(review_output.CELL_FORMAT), "format")

    def test_output_never_contains_content_or_unknown_key_names(self):
        document = copy.deepcopy(self.document)
        document["山田の秘密キー"] = "値"
        document["spreadsheets"][0]["headers"] = [{"sheet": "名簿", "cell": "A1", "value": "山田太郎"}]
        _, out, err = run_check(document)
        for secret in ("山田", "名簿", "サンプル太郎", "評価表_サンプル"):
            self.assertNotIn(secret, out + err)

    def test_unreadable_or_foreign_files_give_exit_code_2_and_no_content(self):
        for raw in (
            b'{"spreadsheets": [ "\xe5\xb1\xb1\xe7\x94\xb0\xe3\x81\xae\xe7\xa7\x98\xe5\xaf\x86',
            b"[1, 2]",
            b'{"spreadsheets": "x"}',
        ):
            with self.subTest(raw=raw[:12]):
                code, out, err = run_check(raw=raw)
                self.assertEqual((code, out), (2, ""))
                self.assertNotIn("山田", err)

    def test_unmasked_validation_help_text_is_not_default(self):
        document = copy.deepcopy(self.document)
        document["spreadsheets"][0]["sheets"][0]["data_validations"] = [
            {"type": "ONE_OF_LIST", "ranges": ["A1"], "input_message": "山田さんに確認"}
        ]
        code, out, err = run_check(document)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("ヘルプテキスト", out)
        self.assertNotIn("山田", out)


if __name__ == "__main__":
    unittest.main()
