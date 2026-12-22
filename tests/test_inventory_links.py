"""棚卸し参照抽出の合成回帰試験．実行も外部接続もしない．"""

import json
import tempfile
import unittest
from pathlib import Path

from gas_samples import changed_through_another_name
from spsheet_auto.inventory_links import gas_links, structure_links

BOOK_A = "bookAlpha1234567890ABCDE"
BOOK_B = "bookBeta1234567890ABCDEF"
IMPORTED = "importedBook1234567890AB"
SETTING_BOOK = "settingBook1234567890ABC"
UNFOLLOWED = "unfollowedBook1234567890"
FAILED = "failedBook1234567890ABCD"
FORM_ID = "formAlpha1234567890ABCDEF"
PARENT_ID = "parentBook1234567890ABCDE"
SCRIPT_ID = "scriptAlpha1234567890ABC"
COMMON = {"fromKind", "fromId", "relation", "toKind", "toId", "resolved"}


def tuples(links):
    return [(link["fromId"], link["relation"], link["toKind"], link["toId"], link["resolved"]) for link in links]


class StructureLinksTest(unittest.TestCase):
    def write_doc(self, document):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "structure.json"
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return path

    def test_extracts_per_book_imports_references_and_unresolved(self):
        document = {
            "format_version": 2,
            "disclosure": "full",
            "extracted_at_utc": "2026-01-01T00:00:00Z",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK_A,
                    "title": "合成台帳",
                    "sheets": [
                        {
                            "name": "シート甲",
                            "sheet_id": 1,
                            "dependencies": [
                                {"reference": "シート乙", "ranges": ["A1"]},
                                {"reference": {"spreadsheet_id": IMPORTED, "resolved": True}, "ranges": ["B1"]},
                                {"reference": {"spreadsheet_id": None, "resolved": False}, "ranges": ["C1"]},
                            ],
                            "dynamic_references": ["D1"],
                            "formula_analysis_issues": [
                                {"cell": "E1", "resolution": "Ambiguous", "warnings": ["候補が複数あります"]}
                            ],
                            "setting_dependencies": [
                                {
                                    "location": {"validation_ranges": ["F1"]},
                                    "dependencies": {
                                        "sheets": ["シート乙"],
                                        "imports": [{"spreadsheet_id": SETTING_BOOK, "resolved": True}],
                                        "dynamic": False,
                                        "unparsed": False,
                                    },
                                },
                                {
                                    "location": {"validation_ranges": ["F2"]},
                                    "dependencies": {"sheets": [], "imports": [], "dynamic": True, "unparsed": False},
                                },
                            ],
                            "pivot_tables": [{"cell": "H1", "unsupported": True}],
                        },
                        {"name": "シート乙", "sheet_id": 2},
                    ],
                    "named_ranges": [{"name": "消費税率", "range": "'シート乙'!B1"}],
                },
                {
                    "spreadsheet_id": BOOK_B,
                    "title": "合成台帳2",
                    "sheets": [
                        {
                            "name": "表",
                            "sheet_id": 0,
                            "dependencies": [
                                {"reference": {"spreadsheet_id": BOOK_A, "resolved": True}, "ranges": ["A1"]}
                            ],
                        }
                    ],
                },
            ],
            "unfollowed_import_ids": [UNFOLLOWED],
            "failed_imports": [{"spreadsheet_id": FAILED}],
        }
        links = structure_links(self.write_doc(document))
        for link in links:
            self.assertEqual(set(link), COMMON)
            self.assertEqual(link["fromKind"], "spreadsheet")
            self.assertEqual(link["toKind"], "spreadsheet")
        self.assertEqual(
            set(tuples(links)),
            {
                (BOOK_A, "reference", "spreadsheet", BOOK_A, True),
                (BOOK_A, "IMPORTRANGE", "spreadsheet", IMPORTED, True),
                (BOOK_A, "IMPORTRANGE", "spreadsheet", None, False),
                (BOOK_A, "dynamic", "spreadsheet", BOOK_A, False),
                (BOOK_A, "unresolved", "spreadsheet", BOOK_A, False),
                (BOOK_A, "IMPORTRANGE", "spreadsheet", SETTING_BOOK, True),
                (BOOK_A, "named-range", "spreadsheet", BOOK_A, True),
                (BOOK_A, "pivot", "spreadsheet", BOOK_A, False),
                (BOOK_B, "IMPORTRANGE", "spreadsheet", BOOK_A, True),
                (None, "IMPORTRANGE", "spreadsheet", UNFOLLOWED, True),
                (None, "IMPORTRANGE", "spreadsheet", FAILED, True),
            },
        )
        # 同じブック内の参照は重複を1件にまとめる．
        self.assertEqual(len(links), 11)
        shown = json.dumps(links, ensure_ascii=False)
        for secret in ("シート甲", "シート乙", "合成台帳", "消費税率", "候補が複数あります"):
            self.assertNotIn(secret, shown)

    def test_pseudonym_book_is_kept_only_when_structure_resolves_it(self):
        book_a = "<spreadsheet-aaaa1111>"
        target = "<spreadsheet-def456>"
        document = {
            "format_version": 2,
            "disclosure": "limited",
            "spreadsheets": [
                {
                    "spreadsheet_id": book_a,
                    "sheets": [
                        {
                            "name": "シート_aaa",
                            "sheet_id": 0,
                            "dependencies": [
                                {"reference": {"spreadsheet_id": target, "resolved": True}, "ranges": ["A1"]},
                                {"reference": {"spreadsheet_id": "short", "resolved": False}, "ranges": ["B1"]},
                            ],
                        }
                    ],
                },
            ],
        }
        links = structure_links(self.write_doc(document))
        self.assertEqual(
            set(tuples(links)),
            {
                (book_a, "IMPORTRANGE", "spreadsheet", target, True),
                (book_a, "IMPORTRANGE", "spreadsheet", None, False),
            },
        )

    def test_no_references_returns_empty(self):
        document = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [{"spreadsheet_id": BOOK_A, "sheets": [{"name": "表", "sheet_id": 0}]}],
        }
        self.assertEqual(structure_links(self.write_doc(document)), [])


class GasLinksTest(unittest.TestCase):
    def assert_link_keys(self, links):
        for link in links:
            self.assertEqual(set(link), COMMON | {"line"})
            self.assertEqual(link["fromKind"], "script")
            self.assertEqual(link["fromId"], SCRIPT_ID)

    def test_literal_and_url_open_resolve_without_leaking_url(self):
        source = "\n".join(
            [
                f"const a = SpreadsheetApp.openById('{BOOK_A}');",
                f"const b = FormApp.openById('{FORM_ID}');",
                f"const c = SpreadsheetApp.openByUrl('https://docs.google.com/spreadsheets/d/{BOOK_B}/edit');",
                f"const d = FormApp.openByUrl('https://docs.google.com/forms/d/{FORM_ID}/viewform');",
                "const e1 = SpreadsheetApp.openById('short');",
                "const e2 = SpreadsheetApp.openByUrl('https://example.invalid/no-id');",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True),
                (SCRIPT_ID, "openById", "form", FORM_ID, True),
                (SCRIPT_ID, "openByUrl", "spreadsheet", BOOK_B, True),
                (SCRIPT_ID, "openByUrl", "form", FORM_ID, True),
                (SCRIPT_ID, "openById", "spreadsheet", None, False),
                (SCRIPT_ID, "openByUrl", "spreadsheet", None, False),
            ],
        )
        self.assertEqual([link["line"] for link in links], [1, 2, 3, 4, 5, 6])
        shown = json.dumps(links, ensure_ascii=False)
        self.assertNotIn("docs.google.com", shown)
        self.assertNotIn("example.invalid", shown)
        self.assertNotIn("https://", shown)

    def test_constant_concat_template_and_object_member_references(self):
        source = "\n".join(
            [
                f"const TARGET = '{BOOK_A}';",
                "const PART = 'bookBeta1234567890ABC';",
                "const OBJ = { ID: PART + 'DEF' };",
                "const ALIAS = TARGET;",
                "function f() {",
                "  SpreadsheetApp.openById(TARGET);",
                "  SpreadsheetApp.openById(OBJ.ID);",
                "  SpreadsheetApp.openById(ALIAS);",
                f"  SpreadsheetApp.openById(`{BOOK_B}`);",
                "  SpreadsheetApp.openById(`${TARGET}`);",
                "  const LOCAL = 'importedBook1234567890AB';",
                "  SpreadsheetApp.openById(LOCAL);",
                "}",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual([link["toId"] for link in links], [BOOK_A, BOOK_B, BOOK_A, BOOK_B, BOOK_A, IMPORTED])
        self.assertTrue(all(link["resolved"] for link in links))

    def test_template_escapes_and_comments_preserve_the_exact_reference(self):
        source = "\\n".join(
            [
                f"SpreadsheetApp.openById(`{BOOK_A}\\x41`);",
                f"SpreadsheetApp.openById(`${{/* id */ '{BOOK_A}'}}`);",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual([(link["toId"], link["resolved"]) for link in links], [(BOOK_A + "A", True), (BOOK_A, True)])

    def test_reassignment_and_shadowing_make_references_unresolved(self):
        source = "\n".join(
            [
                f"const GLOBAL_ID = '{BOOK_A}';",
                "SpreadsheetApp.openById(GLOBAL_ID);",
                "function f(GLOBAL_ID) {",
                "  SpreadsheetApp.openById(GLOBAL_ID);",
                "}",
                f"let CHANGED = '{BOOK_A}';",
                f"CHANGED = '{BOOK_B}';",
                "SpreadsheetApp.openById(CHANGED);",
                f"let SAME = '{BOOK_A}';",
                f"SAME = '{BOOK_A}';",
                "SpreadsheetApp.openById(SAME);",
                f"const CFG = {{ ID: '{BOOK_A}' }};",
                f"CFG.ID = '{BOOK_B}';",
                "SpreadsheetApp.openById(CFG.ID);",
                "function g(dynamicId) {",
                "  SpreadsheetApp.openById(dynamicId);",
                "}",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual(
            [(link["toId"], link["resolved"]) for link in links],
            [
                (BOOK_A, True),
                (None, False),
                (None, False),
                (BOOK_A, True),
                (None, False),
                (None, False),
            ],
        )

    def test_a_book_assigned_later_or_in_a_loop_is_not_reported_as_the_first_one(self):
        head = f"let ID = '{BOOK_A}';\n"
        for body in (
            f"function f() {{ ID = '{BOOK_B}'; }}",
            f"for (ID of ['{BOOK_B}']) {{}}",
            "ID += 'x';",
            f"[ID] = ['{BOOK_B}'];",
            f"function f() {{ if (1) {{ ID = '{BOOK_B}'; }} }}",
        ):
            with self.subTest(body):
                (link,) = gas_links(SCRIPT_ID, f"{head}{body}\nSpreadsheetApp.openById(ID);")
                self.assertEqual((link["toId"], link["resolved"]), (None, False))

    def test_a_property_changed_through_another_name_is_unresolved(self):
        head = f"const C = {{ID: '{BOOK_A}'}};"
        read = "SpreadsheetApp.openById(C.ID).getSheets();"
        for name, code in changed_through_another_name(BOOK_B).items():
            with self.subTest(name):
                opened = [
                    link for link in gas_links("script", f"{head} {code} {read}") if link["relation"] == "openById"
                ]
                self.assertEqual([(link["toId"], link["resolved"]) for link in opened], [(None, False)])
        for code in ("const a = C; f(a.ID);", f"const a = {{...C}}; a.ID = '{BOOK_B}';"):
            with self.subTest(code):
                opened = [
                    link for link in gas_links("script", f"{head} {code} {read}") if link["relation"] == "openById"
                ]
                self.assertEqual([(link["toId"], link["resolved"]) for link in opened], [(BOOK_A, True)])

    def test_sheets_reached_through_callbacks_are_read_from_their_book(self):
        source = f"SpreadsheetApp.openById('{BOOK_A}').getSheets().forEach(s => s.getRange('A1').getValues());"
        links = gas_links(SCRIPT_ID, source)
        self.assertEqual(
            {(link["relation"], link["toId"]) for link in links}, {("openById", BOOK_A), ("readCandidate", BOOK_A)}
        )

    def test_comments_strings_templates_and_regex_are_not_calls(self):
        source = "\n".join(
            [
                f"// SpreadsheetApp.openById('{BOOK_A}')",
                f"/* FormApp.openById('{FORM_ID}') */",
                f"const s = \"SpreadsheetApp.openById('{BOOK_B}')\";",
                f"const t = `FormApp.openByUrl('https://docs.google.com/forms/d/{FORM_ID}')`;",
                r"const r = /SpreadsheetApp\.openById\('x'\)/;",
                f"SpreadsheetApp.openById('{BOOK_A}');",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual([(link["toId"], link["line"]) for link in links], [(BOOK_A, 6)])

    def test_comments_do_not_shift_call_argument_positions(self):
        source = f"SpreadsheetApp.openById(/* target */ ('{BOOK_A}'));"
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual([(link["toId"], link["resolved"]) for link in links], [(BOOK_A, True)])

    def test_block_variables_do_not_hide_or_borrow_the_outer_book(self):
        source = "\n".join(
            [
                f"const ss = SpreadsheetApp.openById('{BOOK_A}');",
                "function f(list) { for (const ss of list) { ss.getRange('A1').getValues(); } }",
                "function g() { try { f(); } catch (ss) { ss.getRange('A1').getValues(); } }",
                f"function h() {{ if (1) {{ const ss = SpreadsheetApp.openById('{BOOK_B}');",
                "ss.getRange('A1').getValues(); }",
                "ss.getRange('A1').setValue(1); }",
                f"function k() {{ let t = ss; if (1) {{ t = SpreadsheetApp.openById('{BOOK_B}'); }}",
                "t.getRange('A1').setValue(1); }",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assertEqual(
            [(link["line"], link["toId"]) for link in links if link["relation"].endswith("Candidate")],
            [(5, BOOK_B), (6, BOOK_A), (8, None)],
        )

    def test_app_aliases_resolve_but_shadowing_and_other_receivers_do_not(self):
        source = "\n".join(
            [
                "const SA = SpreadsheetApp;",
                f"SA.openById('{BOOK_A}');",
                "const other = { openById: function (id) { return id; } };",
                f"other.openById('{BOOK_B}');",
                f"const shadow = (/* arg */ {{app: SpreadsheetApp}}) => SpreadsheetApp.openById('{BOOK_B}');",
                f"const alias = SpreadsheetApp => SpreadsheetApp.openById('{BOOK_B}');",
                "function f(SpreadsheetApp) {",
                f"  SpreadsheetApp.openById('{BOOK_B}');",
                "}",
                "const FAKE = SpreadsheetApp;",
                "function g() {",
                "  const SpreadsheetApp = FAKE;",
                f"  SpreadsheetApp.openById('{IMPORTED}');",
                "}",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual([(link["toId"], link["resolved"]) for link in links], [(BOOK_A, True), (IMPORTED, True)])

    def test_active_and_event_references_use_parent(self):
        source = "\n".join(
            [
                "SpreadsheetApp.getActiveSpreadsheet();",
                "SpreadsheetApp.getActiveSheet().getName();",
                "FormApp.getActiveForm();",
                "function onOpen(e) { return e.source; }",
                "function onEdit(event) { return event.range; }",
            ]
        )
        links = gas_links(SCRIPT_ID, source, parent_id=PARENT_ID, parent_kind="spreadsheet")
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "getActiveSpreadsheet", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "getActiveSheet", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "getActiveForm", "form", None, False),
                (SCRIPT_ID, "event.source", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "event.range", "spreadsheet", PARENT_ID, True),
            ],
        )

        standalone = gas_links(SCRIPT_ID, source)
        self.assertEqual(
            [(link["toKind"], link["toId"], link["resolved"]) for link in standalone],
            [
                ("spreadsheet", None, False),
                ("spreadsheet", None, False),
                ("form", None, False),
                ("spreadsheet", None, False),
                ("spreadsheet", None, False),
            ],
        )

        bound_alias = gas_links(SCRIPT_ID, "SpreadsheetApp.getActive();", parent_id=PARENT_ID, parent_kind="bound")
        self.assertEqual([(link["toId"], link["resolved"]) for link in bound_alias], [(PARENT_ID, True)])

        form_parent = gas_links(SCRIPT_ID, "FormApp.getActiveForm();", parent_id=FORM_ID, parent_kind="form")
        self.assertEqual(
            tuples(form_parent),
            [
                (SCRIPT_ID, "getActiveForm", "form", FORM_ID, True),
            ],
        )

    def test_unknown_parent_event_is_unresolved_not_spreadsheet(self):
        source = "\n".join(
            [
                "function onEdit(e) { return e.source; }",
                "function onEdit2(event) { event.range.getValues(); }",
                "SpreadsheetApp.getActiveSpreadsheet();",
            ]
        )
        for parent_kind in ("unknown", None):
            links = gas_links(SCRIPT_ID, source, parent_id=PARENT_ID, parent_kind=parent_kind)
            self.assertEqual(
                tuples(links),
                [
                    (SCRIPT_ID, "event.source", "unknown", PARENT_ID, False),
                    (SCRIPT_ID, "readCandidate", "unknown", PARENT_ID, False),
                    (SCRIPT_ID, "event.range", "unknown", PARENT_ID, False),
                    (SCRIPT_ID, "getActiveSpreadsheet", "spreadsheet", None, False),
                ],
            )
        # 明示bound互換と既知種別は従来どおり解決する．
        bound = gas_links(
            SCRIPT_ID, "function onEdit(e) { return e.source; }", parent_id=PARENT_ID, parent_kind="bound"
        )
        self.assertEqual(
            tuples(bound),
            [
                (SCRIPT_ID, "event.source", "spreadsheet", PARENT_ID, True),
            ],
        )

    def test_direct_and_variable_chains_become_read_write_candidates(self):
        source = "\n".join(
            [
                f"SpreadsheetApp.openById('{BOOK_A}').getSheetByName('SecretSheet').getRange('A1').getValues();",
                f"const ss = SpreadsheetApp.openById('{BOOK_B}');",
                "const sheet = ss.getSheetByName('SecretSheet');",
                "const range = sheet.getRange('A1:B2');",
                "range.getValues();",
                "range.setValue('secret-value');",
                "sheet.appendRow(['secret-value']);",
                "SpreadsheetApp.openById('short').getSheetByName('SecretSheet').getRange('A1').getValue();",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "readCandidate", "spreadsheet", BOOK_A, True),
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True),
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_B, True),
                (SCRIPT_ID, "readCandidate", "spreadsheet", BOOK_B, True),
                (SCRIPT_ID, "writeCandidate", "spreadsheet", BOOK_B, True),
                (SCRIPT_ID, "writeCandidate", "spreadsheet", BOOK_B, True),
                (SCRIPT_ID, "readCandidate", "spreadsheet", None, False),
                (SCRIPT_ID, "openById", "spreadsheet", None, False),
            ],
        )
        self.assertEqual([link["line"] for link in links], [1, 1, 2, 5, 6, 7, 8, 8])
        shown = json.dumps(links, ensure_ascii=False)
        for secret in ("SecretSheet", "secret-value", "A1:B2"):
            self.assertNotIn(secret, shown)

    def test_form_active_and_event_receivers_become_candidates(self):
        form_source = "\n".join(
            [
                f"const form = FormApp.openById('{FORM_ID}');",
                "form.getResponses();",
                "FormApp.getActiveForm().getResponses();",
            ]
        )
        links = gas_links(SCRIPT_ID, form_source, parent_id=FORM_ID, parent_kind="form")
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "openById", "form", FORM_ID, True),
                (SCRIPT_ID, "readCandidate", "form", FORM_ID, True),
                (SCRIPT_ID, "readCandidate", "form", FORM_ID, True),
                (SCRIPT_ID, "getActiveForm", "form", FORM_ID, True),
            ],
        )

        sheet_source = "\n".join(
            [
                "SpreadsheetApp.getActiveSpreadsheet().getSheetByName('S').getRange('A1').getValue();",
                "function onEdit(e) { const r = e.range; r.getValues(); r.setValues([[1]]); }",
            ]
        )
        links = gas_links(SCRIPT_ID, sheet_source, parent_id=PARENT_ID, parent_kind="spreadsheet")
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "readCandidate", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "getActiveSpreadsheet", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "event.range", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "readCandidate", "spreadsheet", PARENT_ID, True),
                (SCRIPT_ID, "writeCandidate", "spreadsheet", PARENT_ID, True),
            ],
        )

    def test_shadow_reassignment_and_unknown_receivers_are_not_candidates(self):
        source = "\n".join(
            [
                f"const ss = SpreadsheetApp.openById('{BOOK_A}');",
                "ss.getSheetByName('S').getRange('A1').getValues();",
                "function f(ss) { ss.getSheetByName('S').getRange('A1').getValues(); }",
                f"let changed = SpreadsheetApp.openById('{BOOK_A}');",
                f"changed = SpreadsheetApp.openById('{BOOK_B}');",
                "changed.getSheetByName('S').getRange('A1').getValues();",
                "unknown.getRange('A1').getValues();",
                "const fake = { getValues: function () { return []; } };",
                "fake.getValues();",
                "function g() { const inner = SpreadsheetApp.openById('"
                + IMPORTED
                + "'); inner.getSheetByName('S').getRange('A1').setValue(1); }",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True),
                (SCRIPT_ID, "readCandidate", "spreadsheet", BOOK_A, True),
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True),
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_B, True),
                # 受け手changedは両候補ともシートのブックのため，相手不明の辺として残す．
                (SCRIPT_ID, "readCandidate", "spreadsheet", None, False),
                (SCRIPT_ID, "openById", "spreadsheet", IMPORTED, True),
                (SCRIPT_ID, "writeCandidate", "spreadsheet", IMPORTED, True),
            ],
        )
        self.assertEqual([link["line"] for link in links], [1, 2, 4, 5, 6, 10, 10])

    def test_project_shares_top_level_across_files_but_not_function_locals(self):
        from spsheet_auto.inventory_links import gas_links_project

        config = "\n".join(
            [
                f"const TARGET_ID = '{BOOK_A}';",
                "const ss = SpreadsheetApp.openById(TARGET_ID);",
                f"const CFG = {{ id: '{BOOK_B}' }};",
                "function localOnly() {",
                f"  const LOCAL_ONLY = '{IMPORTED}';",
                "  SpreadsheetApp.openById(LOCAL_ONLY);",
                "}",
            ]
        )
        main = "\n".join(
            [
                "SpreadsheetApp.openById(TARGET_ID);",
                "SpreadsheetApp.openById(CFG.id);",
                "ss.getSheetByName('SecretSheet').getRange('A1').getValues();",
                "ss.getSheetByName('SecretSheet').getRange('A1').setValue(1);",
                "function shadow(TARGET_ID) { SpreadsheetApp.openById(TARGET_ID); }",
                "function localShadow() {",
                f"  const TARGET_ID = '{IMPORTED}';",
                "  SpreadsheetApp.openById(TARGET_ID);",
                "}",
                "SpreadsheetApp.openById(LOCAL_ONLY);",
            ]
        )
        links = gas_links_project(SCRIPT_ID, [config, main])
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True),  # config:2
                (SCRIPT_ID, "openById", "spreadsheet", IMPORTED, True),  # config:6
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True),  # main:1
                (SCRIPT_ID, "openById", "spreadsheet", BOOK_B, True),  # main:2
                (SCRIPT_ID, "readCandidate", "spreadsheet", BOOK_A, True),  # main:3
                (SCRIPT_ID, "writeCandidate", "spreadsheet", BOOK_A, True),  # main:4
                (SCRIPT_ID, "openById", "spreadsheet", None, False),  # main:5 引数の影
                (SCRIPT_ID, "openById", "spreadsheet", IMPORTED, True),  # main:8 ローカル宣言の影
                (SCRIPT_ID, "openById", "spreadsheet", None, False),  # main:10 他ファイルの関数は閉じる
            ],
        )
        # 行番号は呼び出し側ファイルのもの（config の定義行ではない）．
        self.assertEqual([link["line"] for link in links], [2, 6, 1, 2, 3, 4, 5, 8, 10])
        shown = json.dumps(links, ensure_ascii=False)
        for secret in ("TARGET_ID", "CFG", "LOCAL_ONLY", "SecretSheet"):
            self.assertNotIn(secret, shown)

    def test_project_conflicting_top_level_values_become_unresolved(self):
        from spsheet_auto.inventory_links import gas_links_project

        config = "\n".join(
            [
                f"const TARGET_ID = '{BOOK_A}';",
                "const ss = SpreadsheetApp.openById(TARGET_ID);",
                f"const CFG = {{ id: '{BOOK_A}' }};",
            ]
        )
        main = "\n".join(
            [
                f"const TARGET_ID = '{BOOK_B}';",
                "CFG.id = '" + BOOK_B + "';",
                "SpreadsheetApp.openById(TARGET_ID);",
                "SpreadsheetApp.openById(CFG.id);",
                "ss.getSheetByName('SecretSheet').getRange('A1').getValues();",
            ]
        )
        links = gas_links_project(SCRIPT_ID, [config, main])
        self.assert_link_keys(links)
        self.assertEqual(
            tuples(links),
            [
                # 同名の最上位宣言が競合するため，単一ファイル内でも解決済みにしない．
                (SCRIPT_ID, "openById", "spreadsheet", None, False),  # config:2
                (SCRIPT_ID, "openById", "spreadsheet", None, False),  # main:3
                (SCRIPT_ID, "openById", "spreadsheet", None, False),  # main:4
                # 受け手はシートのブックだと分かるため，未解決でも辺を残す．
                (SCRIPT_ID, "readCandidate", "spreadsheet", None, False),  # main:5
            ],
        )
        self.assertEqual([link["line"] for link in links], [2, 3, 4, 5])

    def test_project_broken_file_still_resolves_other_files(self):
        from spsheet_auto.inventory_links import gas_links_project

        links = gas_links_project(
            SCRIPT_ID,
            [
                "const BROKEN = ;",
                f"SpreadsheetApp.openById('{BOOK_A}');",
            ],
        )
        self.assertEqual(tuples(links), [(SCRIPT_ID, "openById", "spreadsheet", BOOK_A, True)])
        self.assertEqual(links[0]["line"], 1)

    def test_source_is_never_executed(self):
        source = "\n".join(
            [
                "throw new Error('must not execute');",
                f"SpreadsheetApp.openById('{BOOK_A}');",
            ]
        )
        links = gas_links(SCRIPT_ID, source)
        self.assertEqual([(link["toId"], link["resolved"]) for link in links], [(BOOK_A, True)])
        self.assertNotIn("must not execute", json.dumps(links))

    def test_empty_source_and_invalid_arguments(self):
        self.assertEqual(gas_links(SCRIPT_ID, ""), [])
        self.assertEqual(gas_links(SCRIPT_ID, "function f() {}\n", parent_id=PARENT_ID), [])
        with self.assertRaises(ValueError):
            gas_links("", "function f() {}")
        with self.assertRaises(TypeError):
            gas_links(SCRIPT_ID, None)


if __name__ == "__main__":
    unittest.main()
