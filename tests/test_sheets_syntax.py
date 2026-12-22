"""Independent expectations for production parsing, resolution and disclosure."""

import argparse
import json
import random
import unittest
from importlib import resources

from spsheet_get import formula, redact, review_output, structure
from spsheet_get.syntax import parser


class SheetsSyntaxTest(unittest.TestCase):
    def test_mixed_and_computed_endpoints(self):
        for source, expected in [
            ("=SUM(B2:C$3)", "=SUM(R[0]C[-1]:R3C[0])"),
            ("=SUM(B6:INDEX(A:A,4))", "=SUM(R[4]C[-1]:INDEX(C[-2]:C[-2],4))"),
            ("=INDEX($B:$B,1):C$4", "=INDEX(C2:C2,1):R4C[0]"),
            ("='私''用!'!$C2:$F", "='私''用!'!R[0]C3:C6"),
            ("=$3:6", "=R3:R[4]"),
        ]:
            self.assertEqual(formula.normalize_formula(source, 2, 3), expected)

    def test_translation_and_non_equivalent_groups(self):
        rows = [(i, 3, f'=IF(B{i}:C$3,, "A1")') for i in range(1, 85)]
        rows.extend([(85, 3, '=IF(B85:C$3,"", "A1")'), (86, 3, '=IF(B86:C$4,, "A1")'), (87, 3, '=IF(B87:C$3,, "A2")')])
        rows.extend((i, 3, "=SECRET(") for i in (88, 89))
        sheet = {}
        structure.formula_groups(sheet, rows)
        self.assertEqual([g["count"] for g in sheet["formulas"]], [84, 1, 1, 1, 1, 1])
        self.assertEqual(len(sheet["formula_analysis_issues"]), 2)
        self.assertNotIn("SECRET", str(sheet["formula_analysis_issues"]))

    def test_token_roles_and_positions(self):
        source = '=IF(名簿[受講者]="氏名",,#N/A)&"#N/A"'
        analysis = formula.analyze(source)
        self.assertFalse(analysis.warnings)
        self.assertEqual(
            [t.type for t in analysis.tokens], ["NAME", "NAME", "LABEL", "CMP", "STRING", "ERROR", "STRING"]
        )
        for token in analysis.tokens:
            self.assertEqual(source[token.start_pos : token.end_pos], token)
        self.assertEqual(analysis.calls[0][1][1].data, "omitted")
        self.assertEqual(
            formula.authored_text(source),
            [("table", "名簿"), ("column", "受講者"), ("literal", "氏名"), ("literal", "#N/A")],
        )
        self.assertEqual(formula.analyze('=IF(A1,"",0)').calls[0][1][1].data, "string")

    def test_precedence_and_locale(self):
        root = parser().parse("=1+2*3^4&5=6", start="start").children[0]
        self.assertEqual(root.data, "expr")
        concat = root.children[0]
        self.assertEqual(concat.data, "concat")
        self.assertEqual(concat.children[0].children[2].data, "product")
        self.assertEqual(concat.children[0].children[2].children[2].data, "power")
        for source in ["={A1,B1;C1,D1}", r"={1,5\2,5;3,5\4,5}", "=IF(A1;1,5;0)"]:
            self.assertFalse(formula.analyze(source).warnings, source)
        self.assertEqual(len(formula.analyze("=SUM(1,5)", True).calls[0][1]), 1)
        self.assertEqual(len(formula.analyze("=SUM(1,5)", False).calls[0][1]), 2)

    def test_scoped_names_and_tables(self):
        names = formula.workbook_names(
            {
                "sheets": [
                    {"properties": {"title": "Rates", "sheetId": 0}},
                    {"properties": {"title": "Sales", "sheetId": 3}, "tables": [{"name": "orders"}]},
                ],
                "namedRanges": [{"name": "Rate", "range": {"sheetId": 0}}],
            }
        )
        cases = [
            ("=LET(rate,1,RATE*Orders[金額])", ["Sales"]),
            ("=LET(rate,Rate+1,rate)", ["Rates"]),
            ("=LAMBDA(rate,rate*2)(1)+rate", ["Rates"]),
            ("=LET(rate,1,tax,rate+1,LAMBDA(rate,rate+tax)(2))", []),
            ("=SUM(Orders[[#HEADERS],[#DATA]])", ["Sales"]),
            ("=SUM(orders)", ["Sales"]),
        ]
        for source, titles in cases:
            dep = formula.dependencies(source, names)
            self.assertFalse(dep["unparsed"] or dep["dynamic"], source)
            self.assertEqual(dep["sheets"], titles)
        self.assertEqual(
            redact._formula("=LET(x,1,LET(x,x+1,x)+x)", {}, {}), "=LET(変数1,1,LET(変数2,変数1+1,変数2)+変数1)"
        )

    def test_uncertain_targets_and_embedded_languages(self):
        dep = formula.dependencies('=CUSTOM_FN(UnknownName,QUERY(Data!A2:B,"select Secret!X1",1))')
        self.assertEqual(dep["sheets"], ["Data"])
        self.assertEqual(dep["dynamic_references"], ["UNRESOLVED_FUNCTION", "UNRESOLVED_NAME"])
        for source in ['=INDIRECT("Tab!A1"&A1)', '=INDIRECT("Tab!A1",B1)', '=INDIRECT("Bad!")']:
            self.assertEqual(formula.dependencies(source)["dynamic_references"], ["INDIRECT"])
        self.assertEqual(formula.dependencies('=INDIRECT("Tab!A1")')["sheets"], ["Tab"])

    def test_fail_closed(self):
        for source in [
            "=LET(1)",
            "=LET(A1,1,A1)",
            "=LAMBDA(1)",
            "=LAMBDA(x,x)(1,2)",
            "=LAMBDA(x,)",
            "=Private[#DATA].[name]",
            "=Private[[#DATA],[氏名]].[name]",
            "=Private[氏名].name",
            "=Private!A1+",
            "=Private[氏名",
            "=Private+#SPILL!",
            "={}",
            "SUM(1,2)",
            "=" + ("1" * 10000),
        ]:
            dep = formula.dependencies(source)
            self.assertTrue(dep["unparsed"], source)
            self.assertNotIn("Private", str(dep["parse_warnings"]))
            self.assertEqual(redact._formula(source, {}, {}), redact.HIDDEN)
            self.assertNotIn("Private", formula.normalize_formula(source, 1, 1))

    def test_canaries_in_cells_and_settings(self):
        sources = [
            "=SUM(PrivateTable[点数])",
            "=PrivateTable[資料].[Private Field]",
            "=A2:A4.PrivateTitle",
            "=PrivateTable[[#HEADERS],[氏名]:[点数]]",
            '=LET(PrivateVar,PrivateName,PrivateFn(PrivateVar,"Private""X"))',
            "='Private''Tab'!A1",
            '=QUERY(A1:B,"select Private")',
            '=IF(PrivateName,"Private",',
            '=IMPORTRANGE("Private","Private")',
        ]
        for source in sources:
            rule = {"type": "CUSTOM_FORMULA", "values": [source]}
            doc = {
                "spreadsheets": [
                    {
                        "spreadsheet_id": "z" * 32,
                        "sheets": [
                            {
                                "name": "Private",
                                "formulas": [{"formula": source}],
                                "data_validations": [rule],
                                "conditional_formats": [rule],
                            }
                        ],
                    }
                ]
            }
            result = redact.limited(doc)
            output = json.dumps(result, ensure_ascii=False)
            for secret in ("Private", "点数", "資料", "氏名"):
                self.assertNotIn(secret, output)
            if not formula.analyze(source).warnings:
                self.assertNotIn(redact.HIDDEN, output)

    def test_metadata_to_limited_structure(self):
        class Client:
            def __init__(self):
                self.http_client = self

            def fetch_sheet_metadata(self, spreadsheet_id, params):
                if params["fields"] == structure.META_FIELDS:
                    return {
                        "spreadsheetId": spreadsheet_id,
                        "properties": {"locale": "de_DE", "title": "PrivateBook"},
                        "namedRanges": [{"name": "PrivateRange", "range": {"sheetId": 1}}],
                        "sheets": [
                            {
                                "properties": {
                                    "sheetId": 0,
                                    "title": "PrivateReport",
                                    "sheetType": "GRID",
                                    "gridProperties": {"rowCount": 1, "columnCount": 2},
                                }
                            },
                            {"properties": {"sheetId": 1, "title": "PrivatePrices"}},
                            {"properties": {"sheetId": 2, "title": "PrivateTab"}, "tables": [{"name": "PrivateTable"}]},
                        ],
                    }
                if "PrivateReport" not in params["ranges"]:
                    return {"sheets": []}
                return {
                    "spreadsheetId": spreadsheet_id,
                    "sheets": [
                        {
                            "properties": {"sheetId": 0, "title": "PrivateReport", "sheetType": "GRID"},
                            "data": [
                                {
                                    "rowData": [
                                        {
                                            "values": [
                                                {
                                                    "userEnteredValue": {
                                                        "formulaValue": "=IF(A2;1,5;PrivateRange+SUM(PrivateTable[PrivateLabel]))"
                                                    }
                                                }
                                            ]
                                        }
                                    ]
                                }
                            ],
                        }
                    ],
                }

        args = argparse.Namespace(
            spreadsheet_id="z" * 32,
            header=[],
            follow_id=[],
            mask_ids=True,
            chunk_rows=None,
            disclosure="limited",
            include_setting_values=False,
        )
        text, failed = structure.extract(Client(), args)
        self.assertEqual(failed, 0)
        self.assertNotIn("Private", text)
        self.assertNotIn("_decimal_comma", text)
        doc = json.loads(text)["spreadsheets"][0]
        self.assertEqual(set(doc["overview"][0]["refers_to"]), {"シート2", "シート3"})
        self.assertIn("1,5", doc["sheets"][0]["formulas"][0]["formula"])

    def test_ranges_bounded_by_a_bare_row(self):
        # B2:2 is row 2 from column B rightwards, a Sheets-only form.
        self.assertEqual(formula.normalize_formula("=SUM(B2:2,B2:$2)", 2, 3), "=SUM(R[0]C[-1]:R[0],R[0]C[-1]:R2)")
        self.assertEqual(formula.normalize_formula("=SUM($B$2:$2)", 3, 3), "=SUM(R2C2:R2)")
        self.assertEqual(formula.normalize_formula("=SUM(B2:2)", 2, 3), formula.normalize_formula("=SUM(B3:3)", 3, 3))
        self.assertEqual(formula.dependencies("=SUM(Data!B2:2)")["sheets"], ["Data"])
        self.assertEqual(redact._formula("=SUM(B2:2)", {}, {}), "=SUM(B2:2)")
        dep = formula.dependencies('=INDIRECT("Data!B2:$2")')
        self.assertEqual((dep["sheets"], dep["dynamic"]), (["Data"], False))
        for source in ["=SUM(B2:2.5)", "=SUM(INDEX(A:A,1):2)", "=SUM(A1:0)"]:
            self.assertTrue(formula.dependencies(source)["unparsed"], source)
        self.assertEqual(formula.analyze("=A1:2*3").tokens[-1], "3")

    def test_function_registry(self):
        lines = [
            line
            for line in (resources.files("spsheet_get") / "functions.txt").read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")
        ]
        self.assertEqual(len(lines), len(set(lines)))
        self.assertGreaterEqual(len(lines), 516)
        for name in lines:
            self.assertRegex(name, r"^[A-Z][A-Z0-9_]*(\.[A-Z0-9_]+)*$")
        for source in [
            "=XMATCH(1,A:A)",
            "=N(A1)+T(A1)",
            "=NORM.S.DIST(A1,TRUE)",
            "=ARRAY_CONSTRAIN(A:A,1,1)",
            "=TOCOL(A:B)",
            "=ERROR.TYPE(A1)",
        ]:
            self.assertEqual(formula.dependencies(source)["dynamic_references"], [], source)
            self.assertEqual(redact._formula(source, {}, {}), source)
        self.assertEqual(formula.dependencies("=MyFn(A1)")["dynamic_references"], ["UNRESOLVED_FUNCTION"])
        self.assertEqual(redact._formula("=MyFn(A1)", {}, {}), "=関数1(A1)")

    def test_locale_preference_and_unknown_locale(self):
        self.assertIsNone(formula.uses_decimal_comma(""))
        self.assertIsNone(formula.uses_decimal_comma(None))
        self.assertTrue(formula.uses_decimal_comma("pt_BR"))
        self.assertFalse(formula.uses_decimal_comma("es_MX"))
        self.assertFalse(formula.uses_decimal_comma("ja_JP"))
        # Read differently by the two notations: only a known locale may decide.
        for source in ["=SUM(1,5)", "={1,5}"]:
            self.assertEqual(formula.analyze(source, None).warnings, ("ambiguous_locale",))
            self.assertEqual(redact._formula(source, {}, {}, None), redact.HIDDEN)
        self.assertEqual([str(t) for t in formula.analyze("=SUM(1,5)", False).tokens], ["SUM", "1", "5"])
        self.assertEqual([str(t) for t in formula.analyze("=SUM(1,5)", True).tokens], ["SUM", "1,5"])
        # One notation fails: no ambiguity.
        self.assertEqual([str(t) for t in formula.analyze("=IF(A1;1,5;0)", None).tokens], ["IF", "A1", "1,5", "0"])
        self.assertFalse(formula.analyze("=SUM(A1,5)", None).warnings)

    def test_review_lists_what_limited_disclosure_hides(self):
        source = (
            "=SUM(顧客表[氏名])+LET(秘密変数,1,秘密変数)+社内関数(A1)+A1.[担当者]+A1.属性名"
            "+売上合計+'機密タブ'!A1+NORM.S.DIST(1,TRUE)+\"文字\""
        )
        secrets = {"顧客表", "氏名", "秘密変数", "社内関数", "担当者", "属性名", "売上合計", "機密タブ", "文字"}
        report = review_output.collect(
            {"format_version": 2, "spreadsheets": [{"sheets": [{"name": "S", "formulas": [{"formula": source}]}]}]}
        )
        listed = {text for entries in report.entries.values() for text in entries}
        self.assertEqual(listed - {"S"}, secrets)
        self.assertEqual(set(report.entries["formula_label"]), {"氏名", "担当者", "属性名"})
        hidden = redact._formula(source, {}, {})
        self.assertFalse(any(secret in hidden for secret in secrets), hidden)
        self.assertIn("NORM.S.DIST", hidden)

    def test_pseudonyms_are_shared_within_a_spreadsheet(self):
        doc = {
            "spreadsheets": [
                {
                    "spreadsheet_id": "z" * 32,
                    "sheets": [
                        {"name": "A", "formulas": [{"formula": "=SUM(顧客表[氏名])"}]},
                        {"name": "B", "formulas": [{"formula": "=COUNT(別表[氏名])+COUNT(顧客表[住所])+LET(x,1,x)"}]},
                    ],
                }
            ]
        }
        sheets = redact.limited(doc)["spreadsheets"][0]["sheets"]
        self.assertEqual(sheets[0]["formulas"][0]["formula"], "=SUM(表1[項目1])")
        self.assertEqual(sheets[1]["formulas"][0]["formula"], "=COUNT(表2[項目1])+COUNT(表1[項目2])+LET(変数1,1,変数1)")

    def test_variables_named_like_functions(self):
        # Calling a bound name is valid (a LAMBDA in a variable); calling one that is also
        # a built-in name is not specified by Google, so it is not guessed.
        dep = formula.dependencies('=LET(indirect,"A1",INDIRECT(indirect))')
        self.assertTrue(dep["unparsed"])
        self.assertEqual(dep["parse_warnings"], ["ambiguous_name"])
        self.assertEqual(redact._formula('=LET(indirect,"A1",INDIRECT(indirect))', {}, {}), redact.HIDDEN)
        self.assertEqual(
            redact._formula("=LET(f,LAMBDA(x,x*2),f(3))", {}, {}), "=LET(変数1,LAMBDA(変数2,変数2*2),変数1(3))"
        )
        self.assertFalse(formula.dependencies("=LET(f,LAMBDA(x,x*2),f(3))")["dynamic"])
        self.assertEqual(redact._formula("=LET(sum,1,sum+1)+SUM(A1)", {}, {}), "=LET(変数1,1,変数1+1)+SUM(A1)")
        self.assertTrue(formula.dependencies("=LET(sum,1,SUM(sum))")["unparsed"])

    def test_pseudonym_namespaces(self):
        # A table written bare is the same table; a chip attribute is not a table column.
        aliases = redact.Aliases()
        self.assertEqual(
            redact._formula("=SUM(orders[金額])+SUM(Orders)", {}, {}, aliases=aliases), "=SUM(表1[項目1])+SUM(表1)"
        )
        self.assertEqual(
            redact._formula("=A1.Title&T[Title]&A1.[金額]", {}, {}, aliases=aliases), "=A1.属性1&表2[項目2]&A1.[属性2]"
        )
        self.assertEqual(redact._formula("=単価+単価(1)", {}, {"単価": "名前付き範囲1"}), "=名前付き範囲1+関数1(1)")

    def test_short_identifiers_adjacent_to_range_colon_are_redacted_and_resolved(self):
        self.assertEqual(
            redact._formula("=LET(src,A1,dst,B1,SUM(src:dst))", {}, {}), "=LET(変数1,A1,変数2,B1,SUM(変数1:変数2))"
        )
        self.assertEqual(redact._formula("=SUM(A1:tax)", {}, {"tax": "名前付き範囲1"}), "=SUM(A1:名前付き範囲1)")
        self.assertEqual(redact._formula("=SUM(tax:A1)", {}, {"tax": "名前付き範囲1"}), "=SUM(名前付き範囲1:A1)")
        self.assertEqual(redact._formula("=LET(src,B1,SUM(src:A1))", {}, {}), "=LET(変数1,B1,SUM(変数1:A1))")
        self.assertEqual(formula.analyze("=SUM('集計'!A:A1)").status, "parsed")
        meta = {
            "sheets": [{"properties": {"title": "集計"}}],  # sheetId 0 omitted by Sheets API
            "namedRanges": [{"name": "tax", "range": {}}],
        }
        names = formula.workbook_names(meta)
        self.assertEqual(names[0], {"tax": "集計"})
        for source in ("=SUM(A1:tax)", "=SUM(tax:A1)"):
            self.assertEqual(formula.dependencies(source, names=names)["sheets"], ["集計"])
        self.assertTrue(formula.uses_decimal_comma("DE_DE"))

    def test_generated_inputs_do_not_expose_labels(self):
        rng = random.Random(593)
        tokens = [
            "A1",
            "SECRET",
            "LAMBDA(",
            "LET(",
            '"',
            "[]",
            ".",
            ",",
            ";",
            ":",
            "(",
            ")",
            "1",
            "!",
            "+",
            "{",
            "}",
            "/",
            "[SECRET]",
            "@",
            '"SECRET"',
        ]
        for _ in range(4000):
            source = "=" + "".join(rng.choices(tokens, k=rng.randrange(1, 20)))
            formula.normalize_formula(source, 1, 1)
            formula.dependencies(source)
            self.assertNotIn("SECRET", redact._formula(source, {}, {}))
        for source in [
            "=" + "(" * 4900 + "A1" + ")" * 4900,
            "=" + "F(" * 3200 + "A1" + ")" * 3200,
            "=" + "+" * 9990 + "A1",
        ]:
            self.assertFalse(formula.analyze(source).warnings)
            self.assertNotEqual(redact._formula(source, {}, {}), redact.HIDDEN)
