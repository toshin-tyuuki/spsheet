import time
import unittest
from unittest import mock

from spsheet_core import parse_cell
from spsheet_get import formula


class FormulaParserTest(unittest.TestCase):
    def test_synthetic_reference_families_group_without_reading_literals_as_references(self):
        families = (
            lambda row: f"=SUM(A{row}:C{row})",
            lambda row: f'=IF(A{row}="Data!B2",$B$2+B{row},0)',
            lambda row: f"=Data!A{row}*($C{row}+D$3)",
            lambda row: f'=COUNTIF($A:$A,"Sheet9!C9")+SUM(B{row}:B)',
        )
        expected_dependencies = ([], [], ["Data"], [])
        for family, make_formula in enumerate(families):
            with self.subTest(family=family):
                normalized = {formula.normalize_formula(make_formula(row), row, 5) for row in range(1, 201)}
                self.assertEqual(len(normalized), 1)
                for row in (1, 27, 200):
                    deps = formula.dependencies(make_formula(row))
                    self.assertFalse(deps["unparsed"])
                    self.assertEqual(deps["sheets"], expected_dependencies[family])

    def test_quoted_tab_is_not_a_string_or_function(self):
        tab = """売上"旧" INDIRECT(OFFSET(IMPORTRANGE("""
        source = f"""='{tab}'!A1&"text" """
        deps = formula.dependencies(source)
        self.assertEqual(deps["sheets"], [tab])
        self.assertFalse(deps["dynamic"])
        self.assertFalse(deps["unparsed"])
        self.assertEqual(deps["imports"], [])
        self.assertEqual(formula.authored_text(source), [("sheet", tab), ("literal", "text")])
        self.assertIn(f"'{tab}'!R[0]C[0]", formula.normalize_formula(source, 1, 1))
        self.assertFalse(formula.analyze("""='a"b'!A1""").warnings)
        self.assertEqual(formula.dependencies("""='a"b'!A1+OFFSET(A1,1,0)""")["dynamic_references"], ["OFFSET"])

    def test_indirect_literal_and_computed_targets(self):
        for source, sheets in (
            ('=INDIRECT("A1")', []),
            ('=indirect( "Data!A1:B2" , TRUE)', ["Data"]),
            ("""=INDIRECT("'O''Brien'!R1C1",FALSE)""", ["O'Brien"]),
            ("""=INDIRECT("'売上""旧""'!A1")""", ['売上"旧"']),
        ):
            with self.subTest(source=source):
                deps = formula.dependencies(source)
                self.assertFalse(deps["dynamic"])
                self.assertEqual(deps["dynamic_references"], [])
                self.assertEqual(deps["sheets"], sheets)
                if sheets:
                    self.assertEqual(formula.bind(source).resolution, formula.Resolution.UNRESOLVED)
                catalog = formula.workbook_catalog(
                    {"sheets": [{"properties": {"sheetId": 1, "title": title}} for title in sheets]}
                )
                self.assertEqual(formula.bind(source, catalog=catalog).sheet_dependencies, tuple(sheets))
        for source in ('=INDIRECT("A"&1)', '=INDIRECT("A1")+INDIRECT(B1)', '=INDIRECT(IF(A1,"B1","C1"))'):
            self.assertEqual(formula.dependencies(source)["dynamic_references"], ["INDIRECT"])

    def test_incomplete_expression_is_not_grouped(self):
        self.assertTrue(formula.dependencies("=SUM(A1+)")["unparsed"])
        self.assertNotEqual(formula.normalize_formula("=SUM(A1+)", 1, 1), formula.normalize_formula("=SUM(A1+)", 2, 1))
        self.assertFalse(formula.dependencies('=IF(A1<>"",A1,0)')["unparsed"])
        self.assertFalse(formula.dependencies("=IFERROR('Data#REF! X'!A1,#VALUE!)")["unparsed"])

    def test_relative_and_absolute_references(self):
        self.assertEqual(
            formula.normalize_formula("=SUM(A1,$B2,C$3,$D$4)", 2, 3),
            "=SUM(R[-1]C[-2],R[0]C2,R3C[0],R4C4)",
        )

    def test_ranges_and_open_ranges(self):
        self.assertEqual(
            formula.normalize_formula("=SUM(A:A,$A:$B,3:3,$3:$4)", 5, 4),
            "=SUM(C[-3]:C[-3],C1:C2,R[-2]:R[-2],R3:R4)",
        )
        self.assertEqual(
            formula.normalize_formula("=SUM(A1:B)", 2, 3),
            formula.normalize_formula("=SUM(A2:B)", 3, 3),
        )

    def test_strings_and_quoted_sheet_names(self):
        source = '=IF(A2="x""y",\'集計 表\'!$B3+SUM(C$4,$D$5),"Sheet1!A1")'
        result = formula.normalize_formula(source, 2, 3)
        self.assertIn("'集計 表'!R[1]C2", result)
        self.assertIn('"x""y"', result)
        self.assertIn('"Sheet1!A1"', result)
        self.assertEqual(formula.dependencies("='O''Brien'!A1")["sheets"], ["O'Brien"])

    def test_sheet_names_japanese_and_named_ranges(self):
        deps = formula.dependencies("=合格者!A1+売上合計+LET(rate,0.1,rate*B2)")
        self.assertEqual(deps["sheets"], ["合格者"])
        self.assertFalse(deps["unparsed"])
        normalized = formula.normalize_formula("=売上合計+LET(rate,0.1,rate*B2)", 2, 2)
        self.assertIn("売上合計", normalized)
        self.assertIn("LET", normalized)
        self.assertIn("R[0]C[0]", normalized)

    def test_functions_and_numeric_literals_are_not_references(self):
        deps = formula.dependencies("=ARRAYFORMULA(IF(A1>1E10,LOG10(B2),0.25))")
        self.assertEqual(deps["sheets"], [])
        self.assertFalse(deps["unparsed"])
        self.assertEqual(
            formula.normalize_formula("=ARRAYFORMULA(IF(A1>1E10,LOG10(B2),0.25))", 1, 1),
            "=ARRAYFORMULA(IF(R[0]C[0]>1E10,LOG10(R[1]C[1]),0.25))",
        )

    def test_error_literals_are_not_sheet_names(self):
        formula_text = "=IFERROR(Sheet1!A1,#REF!)+#VALUE!+#DIV/0!+#N/A+#NAME?+#NUM!+#NULL!+#ERROR!+#LOADING..."
        deps = formula.dependencies(formula_text)
        self.assertEqual(deps["sheets"], ["Sheet1"])
        self.assertFalse(deps["unparsed"])
        self.assertEqual(formula.dependencies("='#VALUE'!A1")["sheets"], ["#VALUE"])
        self.assertEqual(formula.dependencies("='#VALUE! archive'!A1")["sheets"], ["#VALUE! archive"])
        unknown = formula.dependencies("=IFERROR(A1,#SPILL!)+Sheet2!B3")
        self.assertEqual(unknown["sheets"], ["Sheet2"])
        self.assertTrue(unknown["unparsed"])

    def test_unknown_or_malformed_syntax_is_unparsed_and_not_groupable(self):
        a = formula.normalize_formula("=A1+#SPILL!", 2, 2)
        b = formula.normalize_formula("=A1+#SPILL!", 3, 2)
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("UNPARSED@R2C2:"))
        dep = formula.dependencies('=IF(A1,"unterminated)')
        self.assertTrue(dep["unparsed"])
        self.assertIn("unbalanced_double_quote", dep["parse_warnings"])
        self.assertNotIn("unterminated", str(dep))
        bracketed = formula.normalize_formula("=External[Book]A1", 2, 2)
        self.assertTrue(bracketed.startswith("UNPARSED@R2C2:"))

    def test_importrange_and_dynamic_functions_keep_contract(self):
        sid = "abcdefghijklmnopqrstuvwxyz1234"
        deps = formula.dependencies(f'=IMPORTRANGE("{sid}","Data!A1:B2")+INDIRECT(C1)+OFFSET(D1,0,0)')
        self.assertEqual(deps["imports"], [{"spreadsheet_id": sid, "resolved": True}])
        self.assertTrue(deps["dynamic"])
        self.assertEqual(deps["dynamic_references"], ["INDIRECT", "OFFSET"])
        self.assertEqual(deps["unresolved_importrange_count"], 0)
        self.assertFalse(deps["unparsed"])


class UnquotedSheetNameTest(unittest.TestCase):
    def test_operators_and_separators_before_an_unquoted_name_are_not_part_of_it(self):
        for text, expected in (
            ("=A1-Sheet2!B1", ["Sheet2"]),
            ("=A1^Sheet2!B1", ["Sheet2"]),
            ("={Sheet2!A1;Sheet3!B2}", ["Sheet2", "Sheet3"]),
            ("=SUM(Sheet2!A1:Sheet3!B2)", ["Sheet2", "Sheet3"]),
        ):
            with self.subTest(text=text):
                deps = formula.dependencies(text)
                self.assertEqual(deps["sheets"], expected)
                self.assertFalse(deps["unparsed"])

    def test_cells_next_to_an_operator_are_normalized_and_grouped(self):
        self.assertEqual(formula.normalize_formula("=A1-Sheet2!B1", 1, 1), "=R[0]C[0]-Sheet2!R[0]C[1]")
        self.assertEqual(
            formula.normalize_formula("=A1-Sheet2!B1", 1, 1),
            formula.normalize_formula("=A2-Sheet2!B2", 2, 1),
        )


class FormulaLimitsTest(unittest.TestCase):
    def test_formula_over_the_length_cap_is_unparsed_not_dependency_free(self):
        limit = formula.MAX_FORMULA_CHARS
        within = "=" + "1+" * ((limit - 2) // 2) + "1"
        self.assertLessEqual(len(within), limit)
        self.assertFalse(formula.dependencies(within)["unparsed"])

        too_long = within + "+Sheet2!A1" + "+1" * 10
        self.assertGreater(len(too_long), limit)
        deps = formula.dependencies(too_long)
        self.assertTrue(deps["unparsed"])
        self.assertEqual(deps["parse_warnings"], ["formula_too_long"])
        self.assertEqual(deps["sheets"], [])
        self.assertTrue(formula.normalize_formula(too_long, 2, 3).startswith("UNPARSED@R2C3:"))
        self.assertNotEqual(formula.normalize_formula(too_long, 2, 3), formula.normalize_formula(too_long, 3, 3))

    def test_sheet_name_length_bound_follows_the_sheets_limit(self):
        name = "a" * 100
        for text in (f"={name}!A1", f"='{name}'!A1"):
            deps = formula.dependencies(text)
            self.assertEqual(deps["sheets"], [name])
            self.assertFalse(deps["unparsed"])
        for text in (f"={name}a!A1", f"='{name}a'!A1"):
            self.assertTrue(formula.dependencies(text)["unparsed"])


class FormulaBindingTest(unittest.TestCase):
    def test_table_indirect_and_let_references_keep_conservative_meaning(self):
        meta = {
            "sheets": [
                {"properties": {"sheetId": 0, "title": "Main"}},
                {"properties": {"sheetId": 8, "title": "Sales"}, "tables": [{"name": "orders"}]},
            ],
            "namedRanges": [{"name": "Tax", "namedRangeId": "tax", "range": {"sheetId": 8}}],
        }
        catalog, names = formula.workbook_catalog(meta), formula.workbook_names(meta)
        table = formula.bind("=SUM(orders)", catalog=catalog, names=names, sheet_id=0)
        self.assertEqual(table.resolution, formula.Resolution.RESOLVED)
        self.assertEqual(table.sheet_dependencies, ("Sales",))
        spelled = formula.bind("=SUM(sales!A1)", catalog=catalog, names=names, sheet_id=0)
        self.assertEqual(spelled.sheet_dependencies, ("Sales",))
        missing = formula.bind('=INDIRECT("Missing!A1")', catalog=catalog, names=names, sheet_id=0)
        self.assertEqual(missing.resolution, formula.Resolution.UNRESOLVED)
        self.assertIsNone(missing.normal_form)
        mixed = formula.bind('=INDIRECT("Sales!A1")+INDIRECT("Missing!A1")', catalog=catalog, names=names, sheet_id=0)
        self.assertEqual(mixed.resolution, formula.Resolution.UNRESOLVED)
        self.assertEqual(
            [ref.resolution for ref in mixed.references if ref.kind == "dynamic"], [formula.Resolution.UNRESOLVED]
        )
        local = formula.bind("=LET(Tax,B2,SUM(A1:Tax))", catalog=catalog, names=names, sheet_id=0)
        self.assertEqual(local.resolution, formula.Resolution.RESOLVED)
        self.assertEqual(local.sheet_dependencies, ())
        collision_meta = {
            **meta,
            "namedRanges": [
                {"name": "orders", "namedRangeId": "nr-orders", "range": {"sheetId": 0}},
            ],
        }
        collision = formula.bind(
            "=orders",
            catalog=formula.workbook_catalog(collision_meta),
            names=formula.workbook_names(collision_meta),
            sheet_id=0,
        )
        self.assertEqual(collision.resolution, formula.Resolution.AMBIGUOUS)
        missing_sheet = {
            **meta,
            "namedRanges": [
                {"name": "Tax", "namedRangeId": "tax", "range": {"sheetId": 77}},
            ],
        }
        unresolved = formula.bind(
            "=Tax",
            catalog=formula.workbook_catalog(missing_sheet),
            names=formula.workbook_names(missing_sheet),
            sheet_id=0,
        )
        self.assertEqual(unresolved.resolution, formula.Resolution.UNRESOLVED)

    def test_formula_groups_include_bound_reference_identity(self):
        from spsheet_get import structure

        meta = {
            "sheets": [{"properties": {"sheetId": 0, "title": "Main"}}],
            "namedRanges": [
                {"name": "Tax", "namedRangeId": "one", "range": {"sheetId": 0}},
                {"name": "Tay", "namedRangeId": "two", "range": {"sheetId": 0}},
            ],
        }
        formulas = [(1, 2, "=SUM(A1:Tax)"), (1, 3, "=SUM(B1:Tay)")]
        sheet = {}
        structure.formula_groups(
            sheet, formulas, formula.workbook_names(meta), catalog=formula.workbook_catalog(meta), sheet_id=0
        )
        self.assertEqual([item["count"] for item in sheet["formulas"]], [1, 1])

    def test_catalog_index_is_reused_without_cross_catalog_name_leakage(self):
        def catalog(sid):
            return formula.workbook_catalog(
                {
                    "sheets": [{"properties": {"sheetId": sid, "title": f"Book{sid}"}}],
                    "namedRanges": [
                        {"name": f"Range{i}", "namedRangeId": f"{sid}-{i}", "range": {"sheetId": sid}}
                        for i in range(500)
                    ],
                }
            )

        formula.catalog_index.cache_clear()
        first, second = catalog(1), catalog(2)
        self.assertEqual(formula.bind("=Range499", catalog=first).sheet_dependencies, ("Book1",))
        self.assertEqual(formula.bind("=Range499", catalog=first).sheet_dependencies, ("Book1",))
        self.assertEqual(formula.bind("=Range499", catalog=second).sheet_dependencies, ("Book2",))
        info = formula.catalog_index.cache_info()
        self.assertEqual((info.misses, info.hits), (2, 1))

    def test_bind_with_shared_index_matches_bind_without_one(self):
        meta = {
            "sheets": [
                {"properties": {"sheetId": 3, "title": "Rates"}},
                {"properties": {"sheetId": 8, "title": "Sales"}, "tables": [{"name": "orders"}]},
            ],
            "namedRanges": [{"namedRangeId": "nr-rate", "name": "Rate", "range": {"sheetId": 3}}],
        }
        catalog = formula.workbook_catalog(meta)
        names = formula.workbook_names(meta)
        index = formula.catalog_index(catalog)
        for source in ("=Rate+A1+Sales!B3+orders[amount]", "=SUM(A:A,1:1,$B$2)", '=Missing+INDIRECT("Sales!A1")'):
            plain = formula.bind(source, 2, 2, sheet_id=8, names=names, catalog=catalog)
            shared = formula.bind(source, 2, 2, sheet_id=8, names=names, catalog=catalog, _index=index)
            self.assertEqual(shared.normal_form, plain.normal_form)
            self.assertEqual(shared.references, plain.references)
            self.assertEqual(formula.derive(shared), formula.derive(plain))

    def test_deep_nested_dependency_analysis_does_not_recurse(self):
        source = "=" + "SUM(" * 600 + "A1" + ")" * 600
        analysis = formula.analyze(source)
        self.assertFalse(analysis.warnings)
        self.assertFalse(formula.dependencies(source, _analysis=analysis)["unparsed"])

    def test_standalone_and_bound_normalization_agree_on_resolved_references(self):
        cases = {
            "=SUM(B2:C$3)": "=SUM(R[0]C[-1]:R3C[0])",
            "=SUM(A:A,$A:$B,3:3,$3:$4)": "=SUM(C[-2]:C[-2],C1:C2,R[1]:R[1],R3:R4)",
            "=SUM($B2,C$3,$D$4,D5)": "=SUM(R[0]C2,R3C[0],R4C4,R[3]C[1])",
            "=LET(Tax,B2,SUM(A1:Tax))": "=LET(Tax,R[0]C[-1],SUM(R[-1]C[-2]:Tax))",
            "=LAMBDA(x,x*2)(A1)": "=LAMBDA(x,x*2)(R[-1]C[-2])",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                bound = formula.bind(source, 2, 3)
                self.assertEqual(bound.resolution, formula.Resolution.RESOLVED)
                self.assertEqual(bound.normal_form, expected)
                self.assertEqual(formula.normalize_formula(source, 2, 3), expected)

    def test_resolved_named_range_endpoints_stay_named_in_bound_normal_form(self):
        meta = {
            "sheets": [{"properties": {"sheetId": 0, "title": "Main"}}],
            "namedRanges": [{"name": "ABC", "namedRangeId": "nr-abc", "range": {"sheetId": 0}}],
        }
        catalog, names = formula.workbook_catalog(meta), formula.workbook_names(meta)
        bound = formula.bind("=SUM(A1:ABC)", 2, 3, sheet_id=0, names=names, catalog=catalog)
        self.assertEqual(bound.resolution, formula.Resolution.RESOLVED)
        self.assertEqual(bound.normal_form, "=SUM(R[-1]C[-2]:ABC)")
        self.assertIn(("named_range", "nr-abc"), [item.identity for item in bound.references])
        # The name endpoint does not shift with the origin column.
        shifted = formula.bind("=SUM(A1:ABC)", 2, 4, sheet_id=0, names=names, catalog=catalog)
        self.assertEqual(shifted.normal_form, "=SUM(R[-1]C[-3]:ABC)")
        # A resolved name on the left of the range stays a name too.
        left = formula.bind("=SUM((ABC):A1)", 2, 3, sheet_id=0, names=names, catalog=catalog)
        self.assertEqual(left.normal_form, "=SUM((ABC):R[-1]C[-2])")
        # Compat names (names without a catalog) resolve the same way.
        compat = formula.bind("=SUM(A1:ABC)", 2, 3, sheet_id=0, names=names)
        self.assertEqual(compat.resolution, formula.Resolution.RESOLVED)
        self.assertEqual(compat.normal_form, "=SUM(R[-1]C[-2]:ABC)")
        # Ordinary and absolute columns still normalize as before.
        for source in ("=SUM(A1:XYZ)", "=SUM(A1:$ABC)", "=SUM(A:A,$A:$B)"):
            with self.subTest(source=source):
                plain = formula.bind(source, 2, 3, sheet_id=0, names=names, catalog=catalog)
                self.assertEqual(plain.normal_form, formula.normalize_formula(source, 2, 3))
        # A standalone name is unchanged.
        standalone = formula.bind("=ABC+A1", 2, 3, sheet_id=0, names=names, catalog=catalog)
        self.assertEqual(standalone.normal_form, "=ABC+R[-1]C[-2]")
        # An ambiguous name endpoint stays ambiguous with no normal form.
        ambiguous = formula.workbook_catalog(
            {
                "sheets": meta["sheets"],
                "namedRanges": [
                    {"name": "ABC", "namedRangeId": "one", "range": {"sheetId": 0}},
                    {"name": "ABC", "namedRangeId": "two", "range": {"sheetId": 0}},
                ],
            }
        )
        unresolved = formula.bind("=SUM(A1:ABC)", 2, 3, sheet_id=0, catalog=ambiguous)
        self.assertEqual(unresolved.resolution, formula.Resolution.AMBIGUOUS)
        self.assertIsNone(unresolved.normal_form)

    def test_unparsed_and_unresolved_keep_distinct_normal_form_contracts(self):
        invalid = formula.bind("=SUM(A1+)", 2, 3)
        self.assertEqual(invalid.analysis.status, "invalid")
        self.assertIsNone(invalid.normal_form)
        self.assertEqual(formula.normalize_formula("=SUM(A1+)", 2, 3), "UNPARSED@R2C3:")
        unresolved = formula.bind("=Unknown+A1", 2, 3)
        self.assertEqual(unresolved.resolution, formula.Resolution.UNRESOLVED)
        self.assertIsNone(unresolved.normal_form)
        self.assertEqual(formula.normalize_formula("=Unknown+A1", 2, 3), "=Unknown+R[-1]C[-2]")

    def test_binding_uses_sheet_and_named_range_ids_and_relative_anchors(self):
        meta = {
            "sheets": [
                {"properties": {"sheetId": 3, "title": "Rates"}},
                {"properties": {"sheetId": 8, "title": "Sales"}, "tables": [{"name": "orders"}]},
            ],
            "namedRanges": [{"namedRangeId": "nr-rate", "name": "Rate", "range": {"sheetId": 3}}],
        }
        bound = formula.bind(
            "=Rate+A1+Sales!B3+orders[amount]",
            2,
            2,
            sheet_id=8,
            names=formula.workbook_names(meta),
            catalog=formula.workbook_catalog(meta),
        )
        self.assertEqual(bound.resolution, formula.Resolution.RESOLVED)
        self.assertEqual(bound.normal_form, "=Rate+R[-1]C[-1]+Sales!R[1]C[0]+orders[amount]")
        self.assertIn(("named_range", "nr-rate"), [item.identity for item in bound.references])
        self.assertIn(("sheet", 8), [item.identity for item in bound.references])
        self.assertIn(("table", "8:orders"), [item.identity for item in bound.references])
        self.assertIn((-1, -1), [item.relative_anchor for item in bound.references])
        self.assertEqual(formula.derive(bound)["sheets"], ["Rates", "Sales"])
        cells = formula.bind("=Sales!B3:C4+A1", 2, 2, sheet_id=3, catalog=formula.workbook_catalog(meta))
        self.assertEqual(
            [item.identity for item in cells.references if item.kind == "cell"],
            [("sheet", 8), ("sheet", 8), ("sheet", 3)],
        )

    def test_ambiguous_unresolved_and_dynamic_references_do_not_get_normal_forms(self):
        ambiguous = formula.workbook_catalog(
            {
                "sheets": [],
                "namedRanges": [
                    {"namedRangeId": "one", "name": "Tax", "range": {"sheetId": 1}},
                    {"namedRangeId": "two", "name": "Tax", "range": {"sheetId": 2}},
                ],
            }
        )
        bound = formula.bind("=Tax+A1", 1, 1, catalog=ambiguous)
        self.assertEqual(bound.resolution, formula.Resolution.AMBIGUOUS)
        self.assertIsNone(bound.normal_form)
        unknown = formula.bind("=UnknownName+A1")
        self.assertEqual(unknown.resolution, formula.Resolution.UNRESOLVED)
        self.assertIsNone(unknown.normal_form)
        dynamic = formula.bind("=OFFSET(A1,1,0)")
        self.assertEqual(dynamic.resolution, formula.Resolution.DYNAMIC)
        self.assertIsNone(dynamic.normal_form)
        column_name_catalog = formula.workbook_catalog(
            {
                "sheets": [],
                "namedRanges": [
                    {"namedRangeId": "column-or-name", "name": "A", "range": {"sheetId": 1}},
                ],
            }
        )
        column_name = formula.bind("=A:A", catalog=column_name_catalog)
        self.assertEqual(column_name.resolution, formula.Resolution.AMBIGUOUS)
        # Ambiguous syntax must not be reported as a runtime-dynamic reference.
        self.assertEqual(formula.derive(column_name)["dynamic_references"], [])
        self.assertIsNone(column_name.normal_form)
        # Sheet-qualified column range is unambiguously a column reference, not the named range "A".
        qualified_catalog = formula.workbook_catalog(
            {
                "sheets": [{"properties": {"sheetId": 1, "title": "Sheet1"}}],
                "namedRanges": [{"namedRangeId": "col-a", "name": "A", "range": {"sheetId": 1}}],
            }
        )
        qualified = formula.bind("=SUM(Sheet1!A:B)", catalog=qualified_catalog)
        self.assertEqual(qualified.resolution, formula.Resolution.RESOLVED)

    def test_parse_results_keep_invalid_unsupported_and_ambiguous_distinct(self):
        self.assertEqual(formula.analyze("=SUM(A1+)").status, "invalid")
        self.assertEqual(formula.analyze("=SUM(A1:2.5)").status, "invalid")
        self.assertEqual(formula.analyze("=SUM(1,5)", None).status, "ambiguous")
        self.assertEqual(formula.bind("=A1", mode="R1C1").analysis.status, "unsupported")

    def test_pathological_formulas_scale_linearly_even_without_the_cap(self):
        # Before the sheet-name bound, each of these took quadratic time
        # (tens of seconds at this size). The margin below is intentionally wide.
        size = 30_000
        cases = ["=" + "-" * size, "=" + "$" * size, "=" + "A1:" * (size // 3), "=" + "#" * size]
        with mock.patch.object(formula, "MAX_FORMULA_CHARS", 10**9):
            for text in cases:
                start = time.perf_counter()
                formula.dependencies(text)
                formula.normalize_formula(text, 1, 1)
                self.assertLess(time.perf_counter() - start, 3.0, text[:6])

    def test_spaces_after_a_sheet_prefix_still_qualify_the_reference(self):
        meta = {"sheets": [{"properties": {"sheetId": i, "title": f"Sheet{i}"}} for i in (1, 2)]}
        catalog = formula.workbook_catalog(meta)
        for text in ("=Sheet2!A1", "=Sheet2! A1", "=SUM('Sheet2'!  B:C)", "=SUM(Sheet2!\n2:3)"):
            with self.subTest(text=text):
                bound = formula.bind(text, sheet_id=1, catalog=catalog)
                self.assertEqual({ref.identity for ref in bound.references if ref.kind != "sheet"}, {("sheet", 2)})

    def test_overlong_row_is_a_parse_failure(self):
        self.assertEqual(parse_cell("A10000000"), (10000000, 1))
        self.assertIsNone(parse_cell("A" + "9" * 5000))

    def test_extract_id_and_column_number_boundaries(self):
        from spsheet_core import column_number, extract_id
        from spsheet_get import compact
        from spsheet_get.cell_args import extract_spreadsheet_id

        sid = "abcdefghijklmnopqrstuv"
        # IMPORTRANGE must not treat whitespace-padded IDs as resolved, while UI input strips whitespace.
        self.assertIsNone(extract_id(f" {sid} "))
        dep = formula.dependencies(f'=IMPORTRANGE(" {sid} ", "Sheet1!A1")')
        self.assertEqual(dep["unresolved_importrange_count"], 1)
        self.assertEqual(extract_spreadsheet_id(f" {sid} "), sid)
        # column_number is 1-based, case-insensitive, and rejects non-ASCII-letter input.
        self.assertEqual((column_number("A"), column_number("z"), column_number("aa")), (1, 26, 27))
        for bad in ("", "1", "A1", "Ａ", "あ"):
            with self.assertRaises(ValueError):
                column_number(bad)
        self.assertEqual(compact.flat({"a": 1}), '{"a": 1}')

    def test_workbook_catalog_defaults_omitted_named_range_sheet_id_to_zero(self):
        meta = {
            "sheets": [{"properties": {"sheetId": 0, "title": "First"}}],
            "namedRanges": [{"namedRangeId": "nr-zero", "name": "Rate", "range": {}}],
        }
        catalog = formula.workbook_catalog(meta)
        bound = formula.bind("=Rate+A1", 2, 2, sheet_id=0, names=formula.workbook_names(meta), catalog=catalog)
        self.assertEqual(bound.resolution, formula.Resolution.RESOLVED)
        self.assertIn(("named_range", "nr-zero"), [item.identity for item in bound.references])
        self.assertEqual(formula.derive(bound)["sheets"], ["First"])


if __name__ == "__main__":
    unittest.main()
