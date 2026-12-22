"""棚卸し詳細GETの合成モック試験．Googleへは接続しない．"""

import json
import sys
import types
import unittest
from unittest.mock import patch

from spsheet_auto import inventory, inventory_fetch

SECRET = "synthetic-secret-canary"
OTHER = "synthetic-other-spreadsheet-123456"
OTHER2 = "synthetic-second-spreadsheet-12345"
OTHER3 = "synthetic-third-spreadsheet-123456"
SECRET_TAB = "synthetic-secret-tab-title"
MISSING_TAB = "synthetic-missing-tab-title"


class FakeTransport:
    def __init__(self, response=None, *, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def get_json(self, url, params):
        self.calls.append((url, dict(params)))
        if self.error is not None:
            raise self.error
        return self.response


def common(row):
    return {key: row[key] for key in ("fromKind", "fromId", "relation", "toKind", "toId", "resolved")}


def _fields_tree(text):
    """Sheetsのfieldsセレクタ文字列を (名前, 子一覧) の階層木に分解する．"""
    pos = 0

    def parse_list():
        nonlocal pos
        items = []
        while True:
            start = pos
            while pos < len(text) and (text[pos].isalnum() or text[pos] == "_"):
                pos += 1
            name = text[start:pos]
            if not name:
                raise AssertionError(f"fieldsの項目を解析できません: {text!r}")
            children = []
            if pos < len(text) and text[pos] == "(":
                pos += 1
                children = parse_list()
                if pos >= len(text) or text[pos] != ")":
                    raise AssertionError(f"fieldsの括弧が閉じられていません: {text!r}")
                pos += 1
            items.append((name, children))
            if pos < len(text) and text[pos] == ",":
                pos += 1
                continue
            return items

    tree = parse_list()
    if pos != len(text):
        raise AssertionError(f"fieldsの解析が途中で止まりました: {text!r}")
    return tree


def _field(name, *children):
    return (name, list(children))


def _prune_by_fields(value, items):
    """fieldsセレクタに従って応答を絞る（実APIの省略を模す）．"""
    if not items:
        return value
    if isinstance(value, list):
        return [_prune_by_fields(item, items) for item in value]
    if isinstance(value, dict):
        return {name: _prune_by_fields(value[name], children) for name, children in items if name in value}
    return value


class FilteringTransport(FakeTransport):
    """fieldsを無視せず，指定された項目だけを返して応答を絞る偽通信．"""

    def get_json(self, url, params):
        self.calls.append((url, dict(params)))
        if self.error is not None:
            raise self.error
        return _prune_by_fields(self.response, _fields_tree(params["fields"]))


class FormLinksTest(unittest.TestCase):
    def test_linked_sheet(self):
        transport = FakeTransport({"formId": "form-1", "linkedSheetId": "sheet-1", "info": {"title": SECRET}})
        rows = inventory_fetch.fetch_links(transport, "form", "form-1")
        self.assertEqual(
            rows,
            [
                {
                    "fromKind": "form",
                    "fromId": "form-1",
                    "relation": "responsesTo",
                    "toKind": "spreadsheet",
                    "toId": "sheet-1",
                    "resolved": True,
                }
            ],
        )
        url, params = transport.calls[0]
        self.assertIn("/forms/form-1", url)
        self.assertEqual(params, {"fields": "formId,linkedSheetId"})
        self.assertNotIn(SECRET, json.dumps(rows))

    def test_unlinked_form_returns_no_link(self):
        transport = FakeTransport({"formId": "form-1"})
        rows = inventory_fetch.fetch_links(transport, "form", "form-1")
        self.assertEqual(rows, [])

    def test_id_mismatch_is_inventory_error_without_body(self):
        transport = FakeTransport({"formId": "other", "linkedSheetId": SECRET})
        with self.assertRaises(inventory.InventoryError) as caught:
            inventory_fetch.fetch_links(transport, "form", "form-1")
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertNotIn("other", str(caught.exception))

    def test_transport_failure_hides_reason(self):
        transport = FakeTransport(error=RuntimeError(SECRET))
        with self.assertRaises(inventory.InventoryError) as caught:
            inventory_fetch.fetch_links(transport, "form", "form-1")
        self.assertNotIn(SECRET, str(caught.exception))


def sheet_response():
    return {
        "spreadsheetId": "sheet-self",
        "properties": {"locale": "en_US"},
        "sheets": [
            {
                "properties": {"sheetId": 7, "title": "Data", "sheetType": "GRID"},
                "data": [
                    {
                        "startRow": 1,
                        "startColumn": 0,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"formulaValue": f'=IMPORTRANGE("x"&A1,"S!A1")&"{SECRET}"'}},
                                    {
                                        "userEnteredValue": {
                                            "formulaValue": f'=IMPORTRANGE("{OTHER}","S!A1")',
                                            "stringValue": SECRET,
                                        },
                                        "dataValidation": {
                                            "condition": {
                                                "type": "ONE_OF_RANGE",
                                                "values": [{"userEnteredValue": f'=IMPORTRANGE("{OTHER2}","S!A1")'}],
                                            }
                                        },
                                    },
                                ]
                            },
                            {
                                "values": [
                                    {"userEnteredValue": {"formulaValue": "=SUM(A1:B1)&INDIRECT(C1)"}},
                                ]
                            },
                        ],
                    }
                ],
                "conditionalFormats": [
                    {
                        "booleanRule": {
                            "condition": {
                                "type": "CUSTOM_FORMULA",
                                "values": [{"userEnteredValue": f'=IMPORTRANGE("{OTHER3}","S!A1")'}],
                            }
                        }
                    }
                ],
            }
        ],
    }


def multi_sheet_response(
    formulas,
    *,
    extra_sheets=((9, SECRET_TAB), (11, "Third Sheet")),
    named_ranges=(),
    tables_by_sheet=None,
    conditional_formula=None,
):
    """Data(7)を先頭に，数式列と追加タブ・名前付き範囲を持つ合成応答を作る．"""
    tables_by_sheet = tables_by_sheet or {}
    sheets = []
    specs = [(7, "Data", list(formulas))]
    specs += [(sid, title, []) for sid, title in extra_sheets]
    for sid, title, sheet_formulas in specs:
        sheet = {
            "properties": {"sheetId": sid, "title": title, "sheetType": "GRID"},
            "data": [
                {
                    "startRow": 0,
                    "startColumn": 0,
                    "rowData": [{"values": [{"userEnteredValue": {"formulaValue": f}}]} for f in sheet_formulas],
                }
            ]
            if sheet_formulas
            else [],
        }
        if tables_by_sheet.get(sid):
            sheet["tables"] = [{"name": name} for name in tables_by_sheet[sid]]
        sheets.append(sheet)
    if conditional_formula is not None:
        sheets[0]["conditionalFormats"] = [
            {
                "booleanRule": {
                    "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": conditional_formula}]}
                }
            }
        ]
    response = {"spreadsheetId": "sheet-self", "properties": {"locale": "en_US"}, "sheets": sheets}
    if named_ranges:
        response["namedRanges"] = list(named_ranges)
    return response


class SpreadsheetLinksTest(unittest.TestCase):
    def test_importrange_dynamic_and_settings_keep_location(self):
        transport = FakeTransport(sheet_response())
        rows = inventory_fetch.fetch_links(transport, "spreadsheet", "sheet-self")
        url, params = transport.calls[0]
        self.assertEqual(url, "https://sheets.googleapis.com/v4/spreadsheets/sheet-self")
        self.assertEqual(params["includeGridData"], "true")
        fields = params["fields"]
        for forbidden in ("stringValue", "effectiveValue", "formattedValue"):
            self.assertNotIn(forbidden, fields)

        import_rows = [row for row in rows if row["relation"] == "IMPORTRANGE"]
        by_to = {(row["toId"], row["location"].get("cell"), row["location"].get("setting")) for row in import_rows}
        self.assertIn((None, "A2", None), by_to)  # 動的IMPORTRANGE
        self.assertIn((OTHER, "B2", None), by_to)  # セル数式
        self.assertIn((OTHER2, "B2", "dataValidation"), by_to)  # 入力規則の設定式
        self.assertIn((OTHER3, None, "conditionalFormats"), by_to)  # 書式条件の設定式

        dynamic_row = next(r for r in import_rows if r["toId"] is None)
        self.assertFalse(dynamic_row["resolved"])
        self.assertTrue(dynamic_row["dynamic"])
        self.assertEqual(dynamic_row["location"], {"sheetId": 7, "cell": "A2"})
        for row in import_rows:
            self.assertEqual(common(row)["fromKind"], "spreadsheet")
            self.assertEqual(common(row)["fromId"], "sheet-self")
            self.assertEqual(row["toKind"], "spreadsheet")
            self.assertEqual(row["relation"], "IMPORTRANGE")
        # INDIRECT(C1) は動的参照として1件だけ残り，同タブのSUM参照は辺を作らない．
        dynamic_rows = [row for row in rows if row["relation"] == "dynamic"]
        self.assertEqual(len(dynamic_rows), 1)
        self.assertIsNone(dynamic_rows[0]["toId"])
        self.assertFalse(dynamic_rows[0]["resolved"])
        self.assertTrue(dynamic_rows[0]["dynamic"])
        self.assertEqual(dynamic_rows[0]["location"], {"sheetId": 7, "cell": "A3"})
        self.assertNotIn("reference", {row["relation"] for row in rows})
        self.assertNotIn(SECRET, json.dumps(rows))

    def test_color_scale_formulas_link_to_the_other_tab(self):
        response = multi_sheet_response([])
        response["sheets"][0]["conditionalFormats"] = [
            {"gradientRule": {"maxpoint": {"type": "NUMBER", "value": f"='{SECRET_TAB}'!A1"}}}
        ]
        rows = inventory_fetch.fetch_links(FilteringTransport(response), "spreadsheet", "sheet-self")
        self.assertEqual([row["location"].get("targetSheetId") for row in rows], [9])

    def test_spreadsheet_fields_hierarchy(self):
        # 括弧の数ではなく階層そのものを固定する：
        # sheets直下の条件書式・フィルター類と data内のセル値欄の位置を取り違えない．
        transport = FakeTransport({"spreadsheetId": "sheet-self", "sheets": []})
        inventory_fetch.fetch_links(transport, "spreadsheet", "sheet-self")
        fields = transport.calls[0][1]["fields"]
        condition = _field(
            "condition", _field("type"), _field("values", _field("userEnteredValue"), _field("relativeDate"))
        )
        expected = [
            _field("spreadsheetId"),
            _field("properties", _field("locale")),
            _field(
                "namedRanges",
                _field("namedRangeId"),
                _field("name"),
                _field(
                    "range",
                    _field("sheetId"),
                    _field("startRowIndex"),
                    _field("endRowIndex"),
                    _field("startColumnIndex"),
                    _field("endColumnIndex"),
                ),
            ),
            _field(
                "sheets",
                _field("properties", _field("sheetId"), _field("title"), _field("sheetType")),
                _field("tables", _field("name")),
                _field(
                    "data",
                    _field("startRow"),
                    _field("startColumn"),
                    _field(
                        "rowData",
                        _field(
                            "values",
                            _field("userEnteredValue", _field("formulaValue")),
                            _field("dataValidation", condition),
                        ),
                    ),
                ),
                _field(
                    "conditionalFormats",
                    _field("booleanRule", condition),
                    _field(
                        "gradientRule",
                        *(_field(point, _field("value")) for point in ("minpoint", "midpoint", "maxpoint")),
                    ),
                ),
                _field("basicFilter", _field("filterSpecs", _field("filterCriteria", condition))),
                _field(
                    "filterViews", _field("filterViewId"), _field("filterSpecs", _field("filterCriteria", condition))
                ),
            ),
        ]
        self.assertEqual(_fields_tree(fields), expected)

    def test_table_reference_resolves_with_fields_filtered_response(self):
        # fieldsで絞った応答でも解決できること．通常の偽通信はfieldsを無視するため，
        # 表名が応答に残らなければ表参照は解決できない．
        response = multi_sheet_response(["=SUM(OtherTable[Amount])"], tables_by_sheet={9: ["OtherTable"]})
        transport = FilteringTransport(response)
        rows = inventory_fetch.fetch_links(transport, "spreadsheet", "sheet-self")
        self.assertEqual(
            [(row["location"].get("cell"), row["location"].get("targetSheetId")) for row in rows], [("A1", 9)]
        )
        self.assertNotIn("OtherTable", json.dumps(rows))

    def test_id_mismatch_and_bad_response(self):
        for response in (
            {"spreadsheetId": "nope", "sheets": []},
            {"spreadsheetId": "sheet-self", "sheets": {"bad": 1}},
            ["not-a-dict"],
        ):
            with self.subTest(response=type(response).__name__):
                with self.assertRaises(inventory.InventoryError):
                    inventory_fetch.fetch_links(FakeTransport(response), "spreadsheet", "sheet-self")

    def test_cross_sheet_references_only(self):
        response = multi_sheet_response(
            [
                f"=SUM('{SECRET_TAB}'!A1:B2)",  # A1 別タブ範囲
                "='Third Sheet'!A1",  # A2 空白入りタブ名
                "=SUM(B1:B3)",  # A3 同一タブのみ
                f"=SUM('{SECRET_TAB}'!A1)+SUM('{SECRET_TAB}'!B2)",  # A4 同一先を重ねる
                "='Data'!A1",  # A5 自タブの明示参照
                "=SUM(OtherTable[Amount])",  # A6 別タブの表
                "=OtherRange",  # A7 別タブの名前付き範囲
                "=SelfRange",  # A8 自タブの名前付き範囲
            ],
            named_ranges=(
                {
                    "name": "OtherRange",
                    "namedRangeId": "synthetic-named-range-id-other",
                    "range": {
                        "sheetId": 9,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": 1,
                    },
                },
                {
                    "name": "SelfRange",
                    "namedRangeId": "synthetic-named-range-id-self",
                    "range": {
                        "sheetId": 7,
                        "startRowIndex": 0,
                        "endRowIndex": 1,
                        "startColumnIndex": 0,
                        "endColumnIndex": 1,
                    },
                },
            ),
            tables_by_sheet={9: ["OtherTable"]},
            conditional_formula=f"='{SECRET_TAB}'!A1",
        )
        rows = inventory_fetch.fetch_links(FakeTransport(response), "spreadsheet", "sheet-self")
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(
                common(row),
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-self",
                    "relation": "reference",
                    "toKind": "spreadsheet",
                    "toId": "sheet-self",
                    "resolved": True,
                },
            )
            self.assertFalse(row["dynamic"])
        by_cell = {}
        for row in rows:
            by_cell.setdefault(row["location"].get("cell"), []).append(row["location"].get("targetSheetId"))
        self.assertEqual(by_cell, {"A1": [9], "A2": [11], "A4": [9], "A6": [9], "A7": [9], None: [9]})
        first = next(row for row in rows if row["location"].get("cell") == "A1")
        self.assertEqual(first["location"], {"sheetId": 7, "cell": "A1", "targetSheetId": 9})
        setting_row = next(row for row in rows if "setting" in row["location"])
        self.assertEqual(
            setting_row["location"],
            {"sheetId": 7, "setting": "conditionalFormats", "settingIndex": 0, "targetSheetId": 9},
        )
        dumped = json.dumps(rows)
        for leaked in (
            SECRET_TAB,
            "Third Sheet",
            "OtherTable",
            "Amount",
            "OtherRange",
            "SelfRange",
            "synthetic-named-range-id-other",
            "synthetic-named-range-id-self",
        ):
            self.assertNotIn(leaked, dumped)

    def test_indirect_and_unresolved_sheet_references(self):
        response = multi_sheet_response(
            [
                f"=INDIRECT(\"'{SECRET_TAB}'!A1\")",  # A1 リテラルで別タブに確定
                "=INDIRECT(B1)",  # A2 セル文字列で動的
                f"=INDIRECT(\"'{MISSING_TAB}'!A1\")",  # A3 存在しないタブを指すリテラル
                "=OFFSET(A1,1,1)",  # A4 ずらし量で動的
                '=INDIRECT("Data!A1")',  # A5 自タブへのリテラル
                f"='{MISSING_TAB}'!A1",  # A6 存在しないタブへの直接参照
                "=SUM(B1:B2)",  # A7 通常の同一タブ参照
                "=MissingName",  # A8 未解決の名前参照
                "=MyFn(A1)",  # A9 参照ではない自作関数
            ]
        )
        rows = inventory_fetch.fetch_links(FakeTransport(response), "spreadsheet", "sheet-self")
        references = [row for row in rows if row["relation"] == "reference"]
        self.assertEqual(len(references), 1)
        self.assertEqual(references[0]["location"], {"sheetId": 7, "cell": "A1", "targetSheetId": 9})
        self.assertEqual(references[0]["toId"], "sheet-self")
        self.assertTrue(references[0]["resolved"])
        dynamic_rows = [row for row in rows if row["relation"] == "dynamic"]
        self.assertEqual({row["location"]["cell"] for row in dynamic_rows}, {"A2", "A3", "A4", "A6", "A8"})
        self.assertEqual(len(dynamic_rows), 5)
        for row in dynamic_rows:
            self.assertIsNone(row["toId"])
            self.assertFalse(row["resolved"])
            self.assertTrue(row["dynamic"])
            self.assertEqual(row["toKind"], "spreadsheet")
            self.assertNotIn("targetSheetId", row["location"])
        dumped = json.dumps(rows)
        self.assertNotIn(SECRET_TAB, dumped)
        self.assertNotIn(MISSING_TAB, dumped)
        self.assertNotIn("MissingName", dumped)
        self.assertNotIn("MyFn", dumped)

    def test_external_import_functions_keep_kind_without_url(self):
        secret_url = f"https://{SECRET}.example.invalid/path"
        response = multi_sheet_response(
            [
                f'=IMPORTXML("{secret_url}","//a")',  # A1
                f'=IMPORTHTML("{secret_url}","table")',  # A2
                f'=IMPORTDATA("{secret_url}")',  # A3
                f'=IMPORTFEED("{secret_url}","1,2")',  # A4
                '="IMPORTXML(""https://synthetic-secret.example.invalid/x"")"',  # A5 文字列中
                f'=ARRAYFORMULA(IMPORTXML("{secret_url}","//b"))',  # A6 配列式の中
                "=MyImportXml(A1)",  # A7 自作関数
                f'=IMPORTXML("{secret_url}",',  # A8 解析できない
            ]
        )
        rows = inventory_fetch.fetch_links(FakeTransport(response), "spreadsheet", "sheet-self")
        got = {(row["relation"], row["location"]["cell"]) for row in rows}
        self.assertEqual(
            got,
            {
                ("IMPORTXML", "A1"),
                ("IMPORTHTML", "A2"),
                ("IMPORTDATA", "A3"),
                ("IMPORTFEED", "A4"),
                ("IMPORTXML", "A6"),
            },
        )
        for row in rows:
            self.assertEqual(row["toKind"], "unknown")
            self.assertIsNone(row["toId"])
            self.assertFalse(row["resolved"])
            self.assertTrue(row["dynamic"])
            self.assertEqual(row["fromId"], "sheet-self")
        dumped = json.dumps(rows)
        self.assertNotIn(secret_url, dumped)
        self.assertNotIn(SECRET, dumped)
        self.assertNotIn("example.invalid", dumped)

    def test_importrange_inside_arrayformula_is_kept(self):
        response = multi_sheet_response(
            [
                f'=ARRAYFORMULA(IMPORTRANGE("{OTHER}","S!A1"))',
                '=ARRAYFORMULA(IMPORTRANGE("x"&A1,"S!A1"))',
            ]
        )
        rows = inventory_fetch.fetch_links(FakeTransport(response), "spreadsheet", "sheet-self")
        self.assertEqual(len(rows), 2)
        resolved, unresolved = rows
        self.assertEqual(resolved["relation"], "IMPORTRANGE")
        self.assertEqual(resolved["toId"], OTHER)
        self.assertTrue(resolved["resolved"])
        self.assertFalse(resolved["dynamic"])
        self.assertEqual(resolved["location"], {"sheetId": 7, "cell": "A1"})
        self.assertEqual(unresolved["relation"], "IMPORTRANGE")
        self.assertIsNone(unresolved["toId"])
        self.assertFalse(unresolved["resolved"])
        self.assertTrue(unresolved["dynamic"])
        self.assertEqual(unresolved["location"], {"sheetId": 7, "cell": "A2"})

    def test_no_links(self):
        response = {"spreadsheetId": "sheet-self", "sheets": []}
        self.assertEqual(inventory_fetch.fetch_links(FakeTransport(response), "spreadsheet", "sheet-self"), [])


class ScriptLinksTest(unittest.TestCase):
    def _install_gas_links(self, behavior):
        module = types.ModuleType("spsheet_auto.inventory_links")

        def gas_links_project(ident, sources, **parent):
            rows = [behavior(ident, source, **parent) for source in sources]
            return [row for found in rows for row in found] if all(isinstance(found, list) for found in rows) else None

        module.gas_links_project = gas_links_project
        return patch.dict(sys.modules, {"spsheet_auto.inventory_links": module})

    def test_calls_gas_links_per_source_and_normalizes(self):
        calls = []

        def gas_links(ident, source, *, parent_id=None, parent_kind=None):
            calls.append((ident, source, parent_id, parent_kind))
            return [
                {
                    "fromKind": "script",
                    "fromId": ident,
                    "relation": "library",
                    "toKind": "script",
                    "toId": "lib-1",
                    "resolved": True,
                    "line": 3,
                    "sourceText": SECRET,
                },
                {
                    "fromKind": "script",
                    "fromId": ident,
                    "relation": "spreadsheet",
                    "toKind": "spreadsheet",
                    "toId": None,
                    "resolved": False,
                },
            ]

        response = {
            "scriptId": "script-1",
            "files": [
                {"name": "Code", "type": "SERVER_JS", "source": f"code {SECRET}"},
                {"name": "appsscript", "type": "JSON", "source": "{}"},
            ],
        }
        transport = FakeTransport(response)
        with self._install_gas_links(gas_links):
            rows = inventory_fetch.fetch_links(
                transport, "script", "script-1", parent_id="sheet-self", parent_kind="spreadsheet"
            )
        self.assertIn("/projects/script-1/content", transport.calls[0][0])
        self.assertEqual(transport.calls[0][1], {"fields": "scriptId,files(source)"})
        self.assertEqual([call[1] for call in calls], [f"code {SECRET}", "{}"])
        self.assertTrue(all(call[2:] == ("sheet-self", "spreadsheet") for call in calls))
        # 重複はまとめ，共通キーだけを残す．
        self.assertEqual(
            rows,
            [
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "library",
                    "toKind": "script",
                    "toId": "lib-1",
                    "resolved": True,
                    "line": 3,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "spreadsheet",
                    "toKind": "spreadsheet",
                    "toId": None,
                    "resolved": False,
                },
            ],
        )
        self.assertNotIn(SECRET, json.dumps(rows))

    def test_calls_gas_project_once_with_all_sources(self):
        calls = []

        def gas_links_project(ident, sources, *, parent_id=None, parent_kind=None):
            calls.append((ident, list(sources), parent_id, parent_kind))
            return [
                {
                    "fromKind": "script",
                    "fromId": ident,
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                    "line": 4,
                }
            ]

        module = types.ModuleType("spsheet_auto.inventory_links")
        module.gas_links_project = gas_links_project
        response = {
            "scriptId": "script-1",
            "files": [
                {"source": f"const A = '{OTHER}';"},
                {"source": "SpreadsheetApp.openById(A);"},
            ],
        }
        with patch.dict(sys.modules, {"spsheet_auto.inventory_links": module}):
            rows = inventory_fetch.fetch_links(
                FakeTransport(response), "script", "script-1", parent_id="sheet-self", parent_kind="spreadsheet"
            )
        self.assertEqual(
            calls, [("script-1", [f"const A = '{OTHER}';", "SpreadsheetApp.openById(A);"], "sheet-self", "spreadsheet")]
        )
        self.assertEqual(
            [common(row) for row in rows],
            [
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                }
            ],
        )

    def test_manifest_libraries(self):
        def gas_links(*_args, **_kwargs):
            return []

        manifest = json.dumps(
            {
                "dependencies": {
                    "libraries": [
                        {"userSymbol": "Common", "libraryId": "libraryscriptid1234567890"},
                        {"userSymbol": "Broken", "libraryId": "short"},
                        {"userSymbol": "NoId"},
                    ]
                }
            }
        )
        response = {"scriptId": "script-1", "files": [{"name": "appsscript", "type": "JSON", "source": manifest}]}
        with self._install_gas_links(gas_links):
            rows = inventory_fetch.fetch_links(FakeTransport(response), "script", "script-1")
        self.assertEqual(
            rows,
            [
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "library",
                    "toKind": "script",
                    "toId": "libraryscriptid1234567890",
                    "resolved": True,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "library",
                    "toKind": "script",
                    "toId": None,
                    "resolved": False,
                },
            ],
        )
        self.assertNotIn("Common", json.dumps(rows))

    def test_id_mismatch_never_calls_gas_links(self):
        def gas_links(*_args, **_kwargs):
            raise AssertionError("must not call")

        transport = FakeTransport({"scriptId": "other", "files": []})
        with self._install_gas_links(gas_links):
            with self.assertRaises(inventory.InventoryError):
                inventory_fetch.fetch_links(transport, "script", "script-1")

    def test_bad_gas_row_and_failure_hide_source(self):
        response = {"scriptId": "script-1", "files": [{"source": SECRET}]}

        def bad_row(*_args, **_kwargs):
            return [{"relation": "x", "toKind": "folder", "toId": SECRET, "resolved": True}]

        with self._install_gas_links(bad_row):
            with self.assertRaises(inventory.InventoryError) as caught:
                inventory_fetch.fetch_links(FakeTransport(response), "script", "script-1")
        self.assertNotIn(SECRET, str(caught.exception))

        def boom(*_args, **_kwargs):
            raise RuntimeError(SECRET)

        with self._install_gas_links(boom):
            with self.assertRaises(inventory.InventoryError) as caught:
                inventory_fetch.fetch_links(FakeTransport(response), "script", "script-1")
        self.assertNotIn(SECRET, str(caught.exception))

    def test_unknown_parent_edge_kept_with_other_rows(self):
        def gas_links(ident, source, *, parent_id=None, parent_kind=None):
            return [
                {
                    "fromKind": "script",
                    "fromId": ident,
                    "relation": "event.source",
                    "toKind": "unknown",
                    "toId": parent_id,
                    "resolved": False,
                    "line": 2,
                },
                {
                    "fromKind": "script",
                    "fromId": ident,
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                    "line": 5,
                },
            ]

        response = {"scriptId": "script-1", "files": [{"source": SECRET}]}
        with self._install_gas_links(gas_links):
            rows = inventory_fetch.fetch_links(
                FakeTransport(response), "script", "script-1", parent_id="outside-1", parent_kind="unknown"
            )
        self.assertEqual(
            [common(row) for row in rows],
            [
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "event.source",
                    "toKind": "unknown",
                    "toId": "outside-1",
                    "resolved": False,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                },
            ],
        )
        self.assertEqual(rows[0]["line"], 2)

    def test_unknown_row_outside_unresolved_parent_is_rejected(self):
        cases = [
            # 既知の親では unknown 辺を作らない．
            ("spreadsheet", "sheet-self", "sheet-self", False),
            ("form", "form-1", "form-1", False),
            # 未解決でも，解決済み・親以外・IDなしの unknown は受け付けない．
            ("unknown", "outside-1", "outside-1", True),
            ("unknown", "outside-1", OTHER, False),
            ("unknown", "outside-1", None, False),
            ("unknown", None, None, False),
        ]
        for parent_kind, parent_id, to_id, resolved in cases:
            with self.subTest(parent_kind=parent_kind, to_id=to_id, resolved=resolved):

                def gas_links(ident, source, *, parent_id=None, parent_kind=None):
                    return [
                        {
                            "fromKind": "script",
                            "fromId": ident,
                            "relation": "event.source",
                            "toKind": "unknown",
                            "toId": to_id,
                            "resolved": resolved,
                        }
                    ]

                response = {"scriptId": "script-1", "files": [{"source": SECRET}]}
                with self._install_gas_links(gas_links):
                    with self.assertRaises(inventory.InventoryError) as caught:
                        inventory_fetch.fetch_links(
                            FakeTransport(response), "script", "script-1", parent_id=parent_id, parent_kind=parent_kind
                        )
                self.assertNotIn(SECRET, str(caught.exception))


class RealGasLinksTest(unittest.TestCase):
    def test_real_gas_links_when_available(self):
        import importlib.util

        if importlib.util.find_spec("spsheet_auto.inventory_links") is None:
            self.skipTest("inventory_links は別担当のため未配置")
        target = "synthetic-other-spreadsheet-123456"
        source = f'const s = SpreadsheetApp.openById("{target}");'
        response = {"scriptId": "script-1", "files": [{"source": source}]}
        rows = inventory_fetch.fetch_links(FakeTransport(response), "script", "script-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            common(rows[0]),
            {
                "fromKind": "script",
                "fromId": "script-1",
                "relation": "openById",
                "toKind": "spreadsheet",
                "toId": target,
                "resolved": True,
            },
        )
        self.assertEqual(rows[0].get("line"), 1)
        self.assertNotIn("SpreadsheetApp", json.dumps(rows))

    def test_real_gas_links_project_across_files(self):
        import importlib.util

        if importlib.util.find_spec("spsheet_auto.inventory_links") is None:
            self.skipTest("inventory_links は別担当のため未配置")
        config = "\n".join(
            [
                f"const TARGET_ID = '{OTHER}';",
                "const ss = SpreadsheetApp.openById(TARGET_ID);",
            ]
        )
        main = "\n".join(
            [
                "SpreadsheetApp.openById(TARGET_ID);",
                "ss.getSheetByName('SecretSheet').getRange('A1').getValues();",
            ]
        )
        response = {"scriptId": "script-1", "files": [{"source": config}, {"source": main}]}
        rows = inventory_fetch.fetch_links(FakeTransport(response), "script", "script-1")
        self.assertEqual(
            [common(row) for row in rows],
            [
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-1",
                    "relation": "readCandidate",
                    "toKind": "spreadsheet",
                    "toId": OTHER,
                    "resolved": True,
                },
            ],
        )
        self.assertEqual([row["line"] for row in rows], [2, 1, 2])
        dumped = json.dumps(rows)
        for secret in ("TARGET_ID", "SecretSheet"):
            self.assertNotIn(secret, dumped)

    def test_real_gas_links_with_unknown_parent(self):
        import importlib.util

        if importlib.util.find_spec("spsheet_auto.inventory_links") is None:
            self.skipTest("inventory_links は別担当のため未配置")
        target = "synthetic-other-spreadsheet-123456"
        source = "\n".join(
            [
                "function onEdit(e) { return e.source; }",
                f"SpreadsheetApp.openById('{target}');",
            ]
        )
        response = {"scriptId": "script-1", "files": [{"source": source}]}
        for parent_kind in ("unknown", None):
            with self.subTest(parent_kind=parent_kind):
                rows = inventory_fetch.fetch_links(
                    FakeTransport(response), "script", "script-1", parent_id="outside-1", parent_kind=parent_kind
                )
                self.assertEqual(
                    [common(row) for row in rows],
                    [
                        {
                            "fromKind": "script",
                            "fromId": "script-1",
                            "relation": "event.source",
                            "toKind": "unknown",
                            "toId": "outside-1",
                            "resolved": False,
                        },
                        {
                            "fromKind": "script",
                            "fromId": "script-1",
                            "relation": "openById",
                            "toKind": "spreadsheet",
                            "toId": target,
                            "resolved": True,
                        },
                    ],
                )


class ReceivedVsParseFailureTest(unittest.TestCase):
    """詳細応答の受信と解析成功は別に記録する．本文・理由は例外にも残さない．"""

    def test_parse_failure_after_receipt_is_marked_received(self):
        transport = FakeTransport({"formId": "other", "linkedSheetId": SECRET})
        with self.assertRaises(inventory.InventoryError) as caught:
            inventory_fetch.fetch_links(transport, "form", "form-1")
        self.assertTrue(getattr(caught.exception, "response_received", None))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_transport_failure_is_marked_not_received(self):
        transport = FakeTransport(error=RuntimeError(SECRET))
        with self.assertRaises(inventory.InventoryError) as caught:
            inventory_fetch.fetch_links(transport, "form", "form-1")
        self.assertFalse(getattr(caught.exception, "response_received", None))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_gas_parse_exception_after_receipt_is_marked_received(self):
        module = types.ModuleType("spsheet_auto.inventory_links")

        def boom(*_args, **_kwargs):
            raise RuntimeError(SECRET)

        module.gas_links_project = boom
        response = {"scriptId": "script-1", "files": [{"source": SECRET}]}
        with patch.dict(sys.modules, {"spsheet_auto.inventory_links": module}):
            with self.assertRaises(inventory.InventoryError) as caught:
                inventory_fetch.fetch_links(FakeTransport(response), "script", "script-1")
        self.assertTrue(getattr(caught.exception, "response_received", None))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_spreadsheet_bad_response_after_receipt_is_marked_received(self):
        transport = FakeTransport({"spreadsheetId": "nope", "sheets": []})
        with self.assertRaises(inventory.InventoryError) as caught:
            inventory_fetch.fetch_links(transport, "spreadsheet", "sheet-self")
        self.assertTrue(getattr(caught.exception, "response_received", None))


class ValidationTest(unittest.TestCase):
    def test_bad_kind_and_id_raise_value_error_without_call(self):
        transport = FakeTransport({})
        for kind, ident in (
            ("folder", "x-1"),
            ("unknown", "x-1"),
            ("form", ""),
            ("form", "a/b"),
            ("form", None),
            ("script", "a b"),
        ):
            with self.subTest(kind=kind, ident=ident):
                with self.assertRaises(ValueError):
                    inventory_fetch.fetch_links(transport, kind, ident)
        self.assertEqual(transport.calls, [])

    def test_missing_transport_method(self):
        with self.assertRaises(ValueError):
            inventory_fetch.fetch_links(object(), "form", "form-1")


if __name__ == "__main__":
    unittest.main()
