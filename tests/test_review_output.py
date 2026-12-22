import argparse
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from spsheet_get import compact, formula
from spsheet_get import review_output as ro
from spsheet_get import structure as s

SID = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
OTHER = "ZYXWVUTSRQPONMLKJIHGFEDCBA9876543210zyxw"


class RichHTTP:
    """Synthetic Sheets responses covering formulas, rules, conditional formats and IMPORTRANGE."""

    def fetch_sheet_metadata(self, spreadsheet_id, params):
        fields = params["fields"]
        if fields == s.META_FIELDS:
            return {
                "spreadsheetId": spreadsheet_id,
                "properties": {"title": "評価表_サンプル", "locale": "ja_JP"},
                "namedRanges": [{"name": "対象者リスト", "range": {"sheetId": 1}}],
                "sheets": [
                    {
                        "properties": {
                            "sheetId": 1,
                            "title": "名簿",
                            "sheetType": "GRID",
                            "gridProperties": {"rowCount": 3, "columnCount": 3},
                        },
                        "conditionalFormats": [
                            {
                                "ranges": [{"sheetId": 1}],
                                "booleanRule": {
                                    "condition": {"type": "TEXT_EQ", "values": [{"userEnteredValue": "サンプル花子"}]},
                                    "format": {"textFormat": {"bold": True}},
                                },
                            }
                        ],
                    },
                    {
                        "properties": {
                            "sheetId": 2,
                            "title": "評価_山田",
                            "sheetType": "GRID",
                            "gridProperties": {"rowCount": 2, "columnCount": 2},
                        },
                        "conditionalFormats": [],
                    },
                ],
            }
        if fields == s.GRID_FIELDS:
            sheet_title = params["ranges"].split("!")[0].strip("'")
            if sheet_title == "名簿":
                rows = [
                    {
                        "values": [
                            {"userEnteredValue": {"formulaValue": '=IF(A2="サンプル太郎","要面談","")'}},
                            {
                                "dataValidation": {
                                    "condition": {
                                        "type": "ONE_OF_LIST",
                                        "values": [{"userEnteredValue": "合格"}, {"userEnteredValue": "不合格"}],
                                    }
                                }
                            },
                            {
                                "userEnteredValue": {
                                    "formulaValue": f'=IMPORTRANGE("https://docs.google.com/spreadsheets/d/{OTHER}","A1")'
                                }
                            },
                        ]
                    },
                    {
                        "values": [
                            {"userEnteredValue": {"formulaValue": '=IF(A3="サンプル太郎","要面談","")'}},
                            {"userEnteredValue": {"formulaValue": "='評価_山田'!B1&\"taro@example.com\""}},
                        ]
                    },
                ]
            else:
                rows = [{"values": [{"userEnteredValue": {"formulaValue": '=VLOOKUP("090-1234-5678",A:B,2,FALSE)'}}]}]
            sheet_id = 1 if sheet_title == "名簿" else 2
            return {
                "spreadsheetId": spreadsheet_id,
                "sheets": [
                    {
                        "properties": {"sheetId": sheet_id, "title": sheet_title, "sheetType": "GRID"},
                        "data": [{"rowData": rows}],
                    }
                ],
            }
        raise AssertionError(fields)


def raw_structure_output():
    client = type("Client", (), {"http_client": RichHTTP()})()
    args = argparse.Namespace(chunk_rows=None, include_setting_values=False, header=[])
    data, imports = s.inspect_one(client, SID, args)
    return {
        "extracted_at_utc": "2026-12-05T00:00:00+00:00",
        "spreadsheets": [data],
        "unfollowed_import_ids": sorted(imports),
    }


def real_structure_output():
    return compact.to_v2(raw_structure_output())


class FormulaHelpersTest(unittest.TestCase):
    def test_authored_text_unescapes_literals_and_skips_references(self):
        self.assertEqual(
            formula.authored_text('=IF(A1="x""y","a","")&Sheet1!B2'),
            [("literal", 'x"y'), ("literal", "a"), ("literal", ""), ("sheet", "Sheet1")],
        )
        self.assertEqual(formula.authored_text("=SUM(A1:B2)"), [])

    def test_unterminated_literal_is_detected(self):
        self.assertIsNone(formula.authored_text('=IF(A1,"山田'))
        self.assertEqual(formula.analyze('=IF(A1,"山田').warnings, ("unbalanced_double_quote",))
        self.assertEqual(formula.authored_text('=IF(A1,"山田")'), [("literal", "山田")])


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.report = ro.collect(real_structure_output())

    def texts(self, category):
        return set(self.report.entries[category])

    def test_every_kind_of_sheet_text_in_a_real_structure_output_is_found(self):
        self.assertEqual(self.texts("title"), {"評価表_サンプル"})
        self.assertEqual(self.texts("named_range"), {"対象者リスト"})
        self.assertEqual(self.texts("sheet"), {"名簿", "評価_山田"})
        self.assertEqual(self.texts("validation"), {"合格", "不合格"})
        self.assertEqual(self.texts("format"), {"サンプル花子"})
        self.assertIn("サンプル太郎", self.texts("literal"))
        self.assertIn("taro@example.com", self.texts("literal"))
        self.assertIn("090-1234-5678", self.texts("literal"))
        self.assertIn(OTHER, self.texts("id"))
        self.assertEqual(self.report.unknown, [])

    def test_identical_literals_are_counted_and_located(self):
        entry = self.report.entries["literal"]["サンプル太郎"]
        self.assertEqual(entry.count, 2)  # two cells share one normalised pattern or appear in two patterns
        self.assertTrue(next(iter(entry.locations)).startswith("名簿!"))

    def test_personal_data_is_flagged(self):
        self.assertEqual(ro.flags_for("taro@example.com"), ["メール"])
        self.assertEqual(ro.flags_for("090-1234-5678"), ["電話番号らしい"])
        self.assertIn("電話番号らしい", ro.flags_for("0312345678"))
        self.assertIn("長い数字列", ro.flags_for("123456789012"))
        self.assertIn("URL", ro.flags_for("see https://example.com"))
        self.assertEqual(ro.flags_for("合格"), [])

    def test_reviewed_cells_headers_and_unparsed_formulas_are_listed(self):
        document = real_structure_output()
        document["spreadsheets"][0]["headers"] = [{"sheet": "名簿", "cell": "A1", "value": "氏名"}]
        document["spreadsheets"][0]["sheets"][0]["formulas"].append(
            {"formula": '=IF(A1,"途中の山田', "normalized": "UNPARSED", "count": 1, "ranges": ["Z9"]}
        )
        document["reviewed_cells"] = [
            {
                "sheet": "名簿",
                "cell": "A2",
                "source": "input",
                "value_type": "string",
                "value": "b3xq7k2m",
                "display_value": "b3xq7k2m",
                "masked": True,
                "mask_group": "氏名",
                "original_value_type": "string",
            },
            {
                "sheet": "名簿",
                "cell": "B2",
                "source": "input",
                "value_type": "number",
                "value": 85,
                "display_value": "85",
            },
        ]
        report = ro.collect(document)
        self.assertEqual(set(report.entries["header"]), {"氏名"})
        self.assertIn('=IF(A1,"途中の山田', report.entries["unparsed"])
        self.assertEqual(len(report.reviewed), 2)
        text = ro.render(report)
        self.assertIn("うち仮名 1 件", text)
        self.assertIn("名簿!B2  数値  85", text)

    def test_reviewed_mask_count_uses_the_saved_masked_flag_not_the_label_prefix(self):
        document = real_structure_output()
        document["reviewed_cells"] = [
            {
                "sheet": "名簿",
                "cell": "A2",
                "source": "input",
                "value_type": "string",
                "value": "〈仮名1〉",
                "display_value": "〈仮名1〉",
            },
            {
                "sheet": "名簿",
                "cell": "A3",
                "source": "input",
                "value_type": "string",
                "value": "〈仮名2〉",
                "display_value": "〈仮名2〉",
                "masked": False,
            },
            {
                "sheet": "名簿",
                "cell": "A4",
                "source": "input",
                "value_type": "string",
                "value": "k7m2p9q4",
                "display_value": "k7m2p9q4",
                "masked": True,
                "mask_group": "氏名",
                "original_value_type": "string",
            },
            {
                "sheet": "名簿",
                "cell": "A5",
                "source": "input",
                "value_type": "string",
                "value": "k7m2p9q4",
                "display_value": "k7m2p9q4",
                "masked": True,
                "mask_group": "部署",
                "original_value_type": "string",
            },
        ]
        text = ro.render(ro.collect(document))
        self.assertIn("承認済みセル値: 4 件（うち仮名 2 件）", text)

    def test_a_reviewed_value_is_flagged_even_when_only_the_saved_value_looks_personal(self):
        document = real_structure_output()
        document["reviewed_cells"] = [
            {
                "sheet": "名簿",
                "cell": "A2",
                "source": "input",
                "value_type": "number",
                "value": 12345678,
                "display_value": "12,345,678",
            },
            {
                "sheet": "名簿",
                "cell": "A3",
                "source": "input",
                "value_type": "string",
                "value": "taro@example.com",
                "display_value": "",
            },
        ]
        text = ro.render(ro.collect(document))
        self.assertIn('⚠ [承認済みセル値] "12345678"  （長い数字列）', text)
        self.assertIn('⚠ [承認済みセル値] "taro@example.com"  （メール）', text)

    def test_unknown_fields_are_reported_rather_than_silently_ignored(self):
        document = real_structure_output()
        document["new_top_level"] = {"secret": "x"}
        document["spreadsheets"][0]["owner_notes"] = "メモ"
        document["spreadsheets"][0]["sheets"][0]["comments"] = ["山田さんへ"]
        report = ro.collect(document)
        self.assertEqual(
            set(report.unknown),
            {"最上位の項目 new_top_level", "スプレッドシート内の項目 owner_notes", "シート内の項目 comments"},
        )
        self.assertIn("知らない項目", ro.render(report))

    def test_color_scale_formulas_are_listed_as_entered_values(self):
        document = real_structure_output()
        document["spreadsheets"][0]["sheets"][0]["conditional_formats"] = [
            {"gradient": {"minpoint": {"type": "NUMBER", "value": '=IF(A1="点の山田",1,0)'}}}
        ]
        report = ro.collect(document)
        self.assertIn("点の山田", report.entries["format"])
        self.assertEqual(report.unknown, [])

    def test_unlisted_rule_text_lands_in_other(self):
        document = real_structure_output()
        document["spreadsheets"][0]["sheets"][0]["data_validations"].append(
            {"rule": {"condition": {"type": "CUSTOM", "note": "個人メモ"}}, "ranges": ["C1"]}
        )
        self.assertEqual(set(ro.collect(document).entries["other"]), {"個人メモ"})

    def test_rule_formulas_contribute_their_string_literals(self):
        document = raw_structure_output()
        document["spreadsheets"][0]["sheets"][1]["data_validations"].append(
            {
                "rule": {
                    "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": '=A1="サンプル次郎"'}]}
                },
                "ranges": ["A1"],
            }
        )
        self.assertIn("サンプル次郎", ro.collect(compact.to_v2(document)).entries["validation"])

    def test_a_value_of_the_wrong_type_is_reported_and_never_crashes(self):
        def broken(path, value):
            document = real_structure_output()
            target = document
            for step in path[:-1]:
                target = target[step]
            target[path[-1]] = value
            return document

        sheet = ("spreadsheets", 0, "sheets", 0)
        cases = [
            (("unfollowed_import_ids",), "x"),
            (("failed_imports",), 5),
            (("reviewed_cells",), 5),
            ((*sheet, "formulas"), 5),
            ((*sheet, "dependencies"), 5),
            ((*sheet, "setting_dependencies"), 5),
            ((*sheet, "data_validations"), 5),
            ((*sheet, "conditional_formats"), "x"),
            (("spreadsheets", 0, "title"), {"a": 1}),
            (("spreadsheets", 0, "spreadsheet_id"), 5),
            ((*sheet, "name"), 5),
        ]
        for path, value in cases:
            with self.subTest(path=path):
                self.assertNotEqual(ro.collect(broken(path, value)).unknown, [])
        nested = real_structure_output()
        nested["spreadsheets"][0]["sheets"][0]["setting_dependencies"] = [
            {"dependencies": {"sheets": 5, "imports": "x"}}
        ]
        self.assertEqual(len(ro.collect(nested).unknown), 2)

    def test_rejects_unversioned_and_unsupported_structure_output(self):
        for document in (raw_structure_output(), dict(real_structure_output(), format_version=99)):
            with self.assertRaises(ValueError):
                ro.collect(document)

    def test_rejects_documents_that_are_not_structure_output(self):
        for document in ([], {}, {"spreadsheets": "x"}):
            with self.subTest(document=document), self.assertRaises(ValueError):
                ro.collect(document)


class UnknownOnlyTest(unittest.TestCase):
    """collect(unknown_only=True) keeps every unknown/format check, lists nothing, parses no formula."""

    def unknowns(self, document, unknown_only):
        return ro.collect(copy.deepcopy(document), unknown_only=unknown_only).unknown

    def test_unknown_findings_match_the_full_collect_in_order(self):
        def sheet(doc):
            return doc["spreadsheets"][0]["sheets"][0]

        def second_sheet(doc):
            return doc["spreadsheets"][0]["sheets"][1]

        cases = {
            "top": lambda d: d.update(new_top=1),
            "book": lambda d: d["spreadsheets"][0].update(new_book=1),
            "sheet": lambda d: sheet(d).update(new_sheet=1),
            "named": lambda d: d["spreadsheets"][0]["named_ranges"][0].update(extra=1),
            "overview": lambda d: d["spreadsheets"][0]["overview"][0].update(extra=1),
            "title_dict": lambda d: d["spreadsheets"][0].update(title={"a": 1}),
            "id_int": lambda d: d["spreadsheets"][0].update(spreadsheet_id=5),
            "sheet_name_int": lambda d: sheet(d).update(name=5),
            "book_nondict": lambda d: d["spreadsheets"].append("x"),
            "sheet_nondict": lambda d: d["spreadsheets"][0]["sheets"].append(7),
            "named_nondict": lambda d: d["spreadsheets"][0].update(named_ranges=["x"]),
            "overview_nondict": lambda d: d["spreadsheets"][0].update(overview=["x"]),
            "refers_nonlist": lambda d: d["spreadsheets"][0]["overview"][0].update(refers_to=5),
            "setting_deps_badtypes": lambda d: sheet(d).update(
                setting_dependencies=[{"dependencies": {"sheets": 5, "imports": "x"}}]
            ),
            "pivot_unknown": lambda d: sheet(d).update(pivot_tables=[{"cell": "A1", "extra": 1}]),
            "pivot_invalid": lambda d: sheet(d).update(pivot_tables=[{"bogus": True}]),
            "pivot_nonlist": lambda d: sheet(d).update(pivot_tables=5),
            "disclosure_bad": lambda d: d.update(disclosure="private-canary"),
            "disclosure_limited": lambda d: d.update(disclosure="limited"),
            "reviewed_nonlist": lambda d: d.update(reviewed_cells=5),
            "unfollowed_nonlist": lambda d: d.update(unfollowed_import_ids="x"),
            "failed_nonlist": lambda d: d.update(failed_imports=5),
            "headers_nonlist": lambda d: d["spreadsheets"][0].update(headers=5),
            "named_nonlist": lambda d: d["spreadsheets"][0].update(named_ranges=5),
            "overview_nonlist": lambda d: d["spreadsheets"][0].update(overview="x"),
            "sheets_nonlist": lambda d: d["spreadsheets"][0].update(sheets=5),
            "formula_badtypes": lambda d: sheet(d).update(
                formulas=[{"formula": 5, "ranges": ["A1"]}, "x", {"count": 1}]
            ),
        }
        for section in ("formulas", "errors", "dependencies", "formula_analysis_issues", "setting_dependencies"):
            cases[f"item_bogus_{section}"] = lambda d, s=section: second_sheet(d).update(**{s: [{"bogus_key": 1}]})
            cases[f"item_nonlist_{section}"] = lambda d, s=section: second_sheet(d).update(**{s: 5})
            cases[f"item_nondict_{section}"] = lambda d, s=section: second_sheet(d).update(**{s: ["x", 7]})
        for section in ro.LIST_SECTIONS:
            cases[f"section_nonlist_{section}"] = lambda d, s=section: second_sheet(d).update(**{s: "x"})
        for name, mutate in cases.items():
            with self.subTest(case=name):
                document = real_structure_output()
                mutate(document)
                self.assertEqual(self.unknowns(document, True), self.unknowns(document, False))

    def test_no_text_is_listed_and_no_formula_is_parsed(self):
        document = real_structure_output()
        document["reviewed_cells"] = [
            {"sheet": "名簿", "cell": "A2", "source": "input", "value_type": "string", "value": "承認値"}
        ]
        with patch.object(formula, "authored_text", wraps=formula.authored_text) as parsed:
            light = ro.collect(copy.deepcopy(document), unknown_only=True)
            self.assertEqual(parsed.call_count, 0)
            full = ro.collect(copy.deepcopy(document))
            self.assertGreater(parsed.call_count, 0)
        self.assertTrue(all(not entries for entries in light.entries.values()))
        self.assertEqual(light.reviewed, [])
        self.assertEqual(light.unknown, [])
        self.assertEqual(light.formulas, full.formulas)
        self.assertIn("サンプル太郎", full.entries["literal"])  # the default listing is untouched

    def test_format_rejections_still_raise(self):
        for document in ([], {}, {"spreadsheets": "x"}, dict(real_structure_output(), format_version=99)):
            with self.subTest(document=repr(document)[:40]), self.assertRaises(ValueError):
                ro.collect(copy.deepcopy(document), unknown_only=True)

    def test_locations_keep_first_seen_order_once(self):
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": SID,
                    "title": "T",
                    "sheets": [
                        {
                            "name": "S",
                            "formulas": [
                                {"formula": '=IF(A1="同じ","値","")', "count": 1, "ranges": ["A1"]},
                                {"formula": '=IF(A2="同じ","値","")', "count": 1, "ranges": ["A1"]},
                                {"formula": '=IF(A3="同じ","値","")', "count": 1, "ranges": ["A2"]},
                            ],
                        }
                    ],
                }
            ],
        }
        entry = ro.collect(document).entries["literal"]["同じ"]
        self.assertEqual(entry.count, 3)
        self.assertEqual(list(entry.locations), ["S!A1", "S!A2"])
        # Older list-shaped construction still works and is deduplicated.
        self.assertEqual(list(ro.Entry(1, ["S!A1", "S!A1", "S!A2"]).locations), ["S!A1", "S!A2"])
        self.assertEqual(list(ro.Entry(1, {"S!A1": None}).locations), ["S!A1"])


class RenderTest(unittest.TestCase):
    def test_summary_lists_flagged_values_first_and_every_category(self):
        text = ro.render(ro.collect(real_structure_output()), source="structure.json", size=2048)
        self.assertLess(text.index("個人情報の可能性"), text.index("--- 数式内の文字列"))
        for expected in (
            "structure.json",
            "評価表_サンプル",
            "対象者リスト",
            '"サンプル太郎" ×2',
            "合格",
            "サンプル花子",
            "taro@example.com",
            "090-1234-5678",
            OTHER,
            "メール",
            "電話番号らしい",
        ):
            self.assertIn(expected, text)
        self.assertIn("保証ではない", text)
        flagged_section = text[text.index("個人情報の可能性") : text.index("--- 文書名")]
        self.assertNotIn("[スプレッドシートID]", flagged_section)  # IDs are listed, but not flagged as personal data

    def test_limit_truncates_and_all_shows_everything(self):
        document = real_structure_output()
        document["spreadsheets"][0]["sheets"][0]["data_validations"].append(
            {
                "rule": {"condition": {"values": [{"userEnteredValue": f"値{i:03d}"} for i in range(60)]}},
                "ranges": ["A1"],
            }
        )
        report = ro.collect(document)
        limited = ro.render(report, limit=5)
        self.assertIn("ほか", limited)
        self.assertNotIn("値059", limited)
        self.assertIn("値059", ro.render(report, show_all=True))

    def test_long_text_is_shortened_in_the_listing(self):
        document = real_structure_output()
        document["spreadsheets"][0]["title"] = "長い" * 200
        text = ro.render(ro.collect(document))
        self.assertNotIn("長い" * 100, text)
        self.assertIn("…", text)
        self.assertIn("長い" * 200, ro.render(ro.collect(document), show_all=True))  # --all does not cut a value

    def test_empty_structure_says_nothing_was_found(self):
        text = ro.render(ro.collect({"format_version": 2, "spreadsheets": []}))
        self.assertIn("見つからなかった", text)


class CommandTest(unittest.TestCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = ro.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_reads_a_file_and_prints_the_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "structure.json"
            path.write_text(json.dumps(real_structure_output(), ensure_ascii=False), encoding="utf-8")
            code, out, err = self.run_main(str(path))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("サンプル太郎", out)

    def test_errors_are_short_and_never_echo_file_content(self):
        with tempfile.TemporaryDirectory() as directory:
            broken = Path(directory) / "broken.json"
            broken.write_text('{"spreadsheets": [ "山田の秘密', encoding="utf-8")
            utf16 = Path(directory) / "utf16.json"
            utf16.write_text(json.dumps(real_structure_output()), encoding="utf-16")
            wrong = Path(directory) / "wrong.json"
            wrong.write_text("[1, 2]", encoding="utf-8")
            for path, hint in (
                (broken, "読めない"),
                (utf16, "UTF-16"),
                (wrong, "構造出力"),
                (Path(directory) / "none.json", "開けない"),
            ):
                with self.subTest(path=path.name):
                    code, out, err = self.run_main(str(path))
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn(hint, err)
                    self.assertNotIn("山田の秘密", err)


if __name__ == "__main__":
    unittest.main()
