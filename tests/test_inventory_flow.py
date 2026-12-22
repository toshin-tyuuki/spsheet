"""棚卸しの横断結合の合成試験．人専用コマンドは実行しない．

フォーム回答先A，AをIMPORTRANGEで読むB，BをopenByIdし親フォームに
結ばれたGASを，合成transportで ``collect_inventory`` に読ませ，保存JSONを
経て ``build_ai_brief`` まで通す．抽出モジュールはmockせず実物を使う．
"""

import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from spsheet_auto import inventory, inventory_results

NOW = datetime(2026, 12, 19, 1, 2, 3, tzinfo=timezone.utc)

# openById の解決には20文字以上のID形が必要なため，合成IDもその形にする．
SHEET_A = "flowSheetArawId123456789"  # フォームの回答先
SHEET_B = "flowSheetBrawId123456789"  # AをIMPORTRANGEで読むシート
SHEET_OUTSIDE = "flowSheetCrawId123456789"  # 範囲外（URL・コメント内だけ）
FORM_ANSWER = "flowFormAnswerRawId12345"  # 回答先がAのフォーム
FORM_PARENT = "flowGasParentRawId123456"  # GASの親フォーム
SCRIPT_ID = "flowGasScriptRawId123456"  # BをopenByIdするGAS
OUTSIDE_SCRIPT = "flowOutsideScriptRawId12"  # 明示されなかったGASファイル

ANSWER_FORM_NAME = "Raw Flow Answer Form Name"
PARENT_FORM_NAME = "Raw Flow Parent Form Name"
SHEET_A_NAME = "Raw Flow Answer Sheet Name"
SHEET_B_NAME = "Raw Flow Importer Sheet Name"
SHEET_OUTSIDE_NAME = "Raw Flow Outside Sheet Name"
GAS_TITLE = "Raw Flow Bound Gas Title"
GAS_FILE_NAME = "Raw Flow Gas File Name"
OUTSIDE_SCRIPT_NAME = "Raw Flow Outside Script Name"
RAW_TAB_NAME = "RawFlowTabName"

# 詳細GETの中身にだけ置くcanary．抽出結果にもブリーフにも残ってはいけない．
SOURCE_CANARY = "rawSourceCanaryFlow999"
FORMULA_CANARY = "rawFormulaCanaryFlow999"
CELL_VALUE_CANARY = "rawCellValueCanaryFlow999"
FORM_DETAIL_CANARY = "rawFormDetailCanaryFlow999"
URL_CANARY = "rawUrlCanaryFlow999"

RAW_IDS = (SHEET_A, SHEET_B, SHEET_OUTSIDE, FORM_ANSWER, FORM_PARENT, SCRIPT_ID, OUTSIDE_SCRIPT)
RAW_NAMES = (
    ANSWER_FORM_NAME,
    PARENT_FORM_NAME,
    SHEET_A_NAME,
    SHEET_B_NAME,
    SHEET_OUTSIDE_NAME,
    GAS_TITLE,
    GAS_FILE_NAME,
    OUTSIDE_SCRIPT_NAME,
    RAW_TAB_NAME,
)
CANARIES = (
    SOURCE_CANARY,
    FORMULA_CANARY,
    CELL_VALUE_CANARY,
    FORM_DETAIL_CANARY,
    URL_CANARY,
    "docs.google.com",
    "https://",
)

GAS_SOURCE = "\n".join(
    [
        f"// flow synthetic source {SOURCE_CANARY}",
        f"const flowOutsideUrl = 'https://docs.google.com/spreadsheets/d/{SHEET_OUTSIDE}/edit?{URL_CANARY}=1';",
        "function flowMain() {",
        f"  const flowLocalCanary = '{SOURCE_CANARY}';",
        f"  return SpreadsheetApp.openById('{SHEET_B}');",
        "}",
        f"// SpreadsheetApp.openById('{SHEET_OUTSIDE}');",
    ]
)
OPEN_BY_ID_LINE = 5


def _drive_file(ident, name, mime_type, **extra):
    row = {
        "id": ident,
        "name": name,
        "mimeType": mime_type,
        "parents": [],
        "createdTime": "2026-01-01T00:00:00Z",
        "modifiedTime": "2026-02-01T00:00:00Z",
        "trashed": False,
    }
    row.update(extra)
    return row


def _sheet_b_response():
    return {
        "spreadsheetId": SHEET_B,
        "properties": {"locale": "en_US"},
        "sheets": [
            {
                "properties": {"sheetId": 7, "title": RAW_TAB_NAME, "sheetType": "GRID"},
                "data": [
                    {
                        "startRow": 0,
                        "startColumn": 0,
                        "rowData": [
                            {
                                "values": [
                                    {
                                        "userEnteredValue": {
                                            "formulaValue": f'=IMPORTRANGE("{SHEET_A}","{RAW_TAB_NAME}!A1:B2")',
                                            "stringValue": CELL_VALUE_CANARY,
                                        }
                                    },
                                    {"userEnteredValue": {"formulaValue": f'=SUM(A1)&"{FORMULA_CANARY}"'}},
                                ]
                            }
                        ],
                    }
                ],
            }
        ],
    }


class FlowTransport:
    """Drive列挙・projects.get・フォーム／シート／GAS詳細GETだけを返す合成transport．"""

    def __init__(self):
        self.calls = []

    def get_json(self, url, params):
        self.calls.append((url, dict(params)))
        if url.endswith("/drive/v3/files"):
            query = params["q"]
            if inventory.SPREADSHEET_MIME in query:
                return {
                    "files": [
                        _drive_file(SHEET_B, SHEET_B_NAME, inventory.SPREADSHEET_MIME),
                        _drive_file(SHEET_OUTSIDE, SHEET_OUTSIDE_NAME, inventory.SPREADSHEET_MIME),
                        _drive_file(SHEET_A, SHEET_A_NAME, inventory.SPREADSHEET_MIME),
                    ]
                }
            if inventory.FORM_MIME in query:
                return {
                    "files": [
                        _drive_file(FORM_PARENT, PARENT_FORM_NAME, inventory.FORM_MIME),
                        _drive_file(FORM_ANSWER, ANSWER_FORM_NAME, inventory.FORM_MIME),
                    ]
                }
            return {
                "files": [
                    _drive_file(SCRIPT_ID, GAS_FILE_NAME, inventory.SCRIPT_MIME),
                    _drive_file(OUTSIDE_SCRIPT, OUTSIDE_SCRIPT_NAME, inventory.SCRIPT_MIME),
                ]
            }
        if "/forms.googleapis.com/" in url:
            if url.rsplit("/", 1)[1] != FORM_ANSWER:
                raise AssertionError(f"unexpected form detail fetch: {url}")
            return {
                "formId": FORM_ANSWER,
                "linkedSheetId": SHEET_A,
                "info": {"title": FORM_DETAIL_CANARY, "description": FORMULA_CANARY},
            }
        if "/sheets.googleapis.com/" in url:
            if url.rsplit("/", 1)[1] != SHEET_B:
                raise AssertionError(f"unexpected spreadsheet detail fetch: {url}")
            return _sheet_b_response()
        if url.endswith("/content"):
            if url.split("/projects/")[1].split("/")[0] != SCRIPT_ID:
                raise AssertionError(f"unexpected script content fetch: {url}")
            return {
                "scriptId": SCRIPT_ID,
                "files": [
                    {"name": "Code", "type": "SERVER_JS", "source": GAS_SOURCE},
                    {"name": "appsscript", "type": "JSON", "source": "{}"},
                ],
            }
        if "/script.googleapis.com/v1/projects/" in url:
            if url.rsplit("/", 1)[1] != SCRIPT_ID:
                raise AssertionError(f"unexpected project fetch: {url}")
            return {
                "scriptId": SCRIPT_ID,
                "title": GAS_TITLE,
                "parentId": FORM_PARENT,
                "createTime": "2026-01-01T00:00:00Z",
                "updateTime": "2026-03-01T00:00:00Z",
            }
        raise AssertionError(f"unexpected synthetic url: {url}")


def _signatures(brief):
    kinds = {node["ref"]: node["kind"] for node in brief["nodes"]}
    return {
        (
            edge["relation"],
            edge["traversal"],
            edge["depth"],
            edge["dataFlow"],
            edge["resolved"],
            kinds.get(edge["from"]),
            kinds.get(edge["to"]),
        )
        for edge in brief["edges"]
    }


def _edge(brief, relation):
    matches = [edge for edge in brief["edges"] if edge["relation"] == relation]
    assert len(matches) == 1, relation
    return matches[0]


class InventoryFlowTest(unittest.TestCase):
    def collect(self):
        """明示対象だけを詳査し，保存JSONを往復させた結果とtransportを返す．"""
        transport = FlowTransport()
        with tempfile.TemporaryDirectory() as folder:
            result = inventory.collect_inventory(
                transport,
                [],
                executions=False,
                now=NOW,
                form_ids=[FORM_ANSWER],
                sheet_ids=[SHEET_B],
                gas_ids=[SCRIPT_ID],
            )
            saved = Path(folder) / "inventory-flow.json"
            saved.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            loaded = json.loads(saved.read_text(encoding="utf-8"))
        return transport, result, loaded

    def assert_no_raw(self, text):
        for raw in (*RAW_IDS, *RAW_NAMES, *CANARIES):
            self.assertNotIn(raw, text)

    def test_collect_extracts_chain_without_following_detected_targets(self):
        transport, _result, loaded = self.collect()

        relations = {
            (e["fromKind"], e["fromId"], e["relation"], e["toKind"], e["toId"], e["resolved"])
            for e in loaded["relations"]
        }
        self.assertEqual(
            relations,
            {
                ("form", FORM_ANSWER, "responsesTo", "spreadsheet", SHEET_A, True),
                ("spreadsheet", SHEET_B, "IMPORTRANGE", "spreadsheet", SHEET_A, True),
                ("script", SCRIPT_ID, "openById", "spreadsheet", SHEET_B, True),
                ("script", SCRIPT_ID, "boundTo", "form", FORM_PARENT, True),
            },
        )
        by_relation = {e["relation"]: e for e in loaded["relations"]}
        self.assertEqual(by_relation["IMPORTRANGE"].get("location"), {"sheetId": 7, "cell": "A1"})
        self.assertEqual(by_relation["openById"].get("line"), OPEN_BY_ID_LINE)

        summary = loaded["summary"]
        self.assertEqual(summary["relation_targets"], 3)
        self.assertEqual(summary["relation_fetched"], 3)
        self.assertEqual(summary["relation_failed"], 0)
        self.assertEqual(summary["bound_to_enumerated_form"], 1)
        self.assertEqual(summary["bound_to_enumerated_parent"], 1)
        checks = {(c["kind"], c["id"]): c["status"] for c in loaded["relationChecks"]}
        self.assertEqual(
            checks,
            {
                ("form", FORM_ANSWER): "ok",
                ("spreadsheet", SHEET_B): "ok",
                ("script", SCRIPT_ID): "ok",
                ("script", OUTSIDE_SCRIPT): "candidate",
            },
        )
        project = loaded["scriptProjects"][0]
        self.assertEqual(project["parentForm"]["id"], FORM_PARENT)
        self.assertIsNone(project["parentSpreadsheet"])

        # 検出先（A・親フォーム・範囲外）は勝手に詳査しない．詳細GETは明示対象だけ．
        detail_urls = [
            url
            for url, _ in transport.calls
            if "forms.googleapis.com" in url or "sheets.googleapis.com" in url or url.endswith("/content")
        ]
        self.assertEqual(
            detail_urls,
            [
                f"https://forms.googleapis.com/v1/forms/{FORM_ANSWER}",
                f"https://sheets.googleapis.com/v4/spreadsheets/{SHEET_B}",
                f"https://script.googleapis.com/v1/projects/{SCRIPT_ID}/content",
            ],
        )
        for forbidden in (SHEET_A, SHEET_OUTSIDE, FORM_PARENT, OUTSIDE_SCRIPT):
            self.assertFalse(any(forbidden in url for url, _ in transport.calls), forbidden)
        self.assertFalse(any("metrics" in url or "listScriptProcesses" in url for url, _ in transport.calls))
        sheet_params = next(params for url, params in transport.calls if "sheets.googleapis.com" in url)
        self.assertEqual(sheet_params["includeGridData"], "true")
        for forbidden in ("stringValue", "effectiveValue", "formattedValue"):
            self.assertNotIn(forbidden, sheet_params["fields"])

        # 名前とIDは非公開の棚卸し結果には入る（ブリーフ側で伏せる対象）．
        whole = json.dumps(loaded, ensure_ascii=False)
        for kept in (SHEET_A_NAME, GAS_TITLE, FORM_PARENT):
            self.assertIn(kept, whole)
        # 数式・ソース・セル値・URL・詳細GETの余分な文言は結果へ残さない．
        for leaked in (*CANARIES, RAW_TAB_NAME, "SpreadsheetApp"):
            self.assertNotIn(leaked, whole)

    def test_ai_brief_from_answer_sheet_crosses_upstream_to_downstream(self):
        _transport, _result, loaded = self.collect()
        brief = inventory_results.build_ai_brief(loaded, SHEET_A)

        self.assertEqual(brief["format"], "spsheet-inventory-ai-brief-v1")
        self.assertTrue(brief["found"])
        self.assertFalse(brief["truncated"])
        self.assertEqual(Counter(node["kind"] for node in brief["nodes"]), {"spreadsheet": 2, "form": 2, "script": 1})
        # Aから上流へIMPORTRANGEと回答の元を辿り，GASで向きを変えて
        # 下流のboundTo（親フォーム）まで届く混合方向の経路．
        self.assertEqual(
            _signatures(brief),
            {
                ("responsesTo", "upstream", 1, "forward", True, "form", "spreadsheet"),
                ("IMPORTRANGE", "upstream", 1, "reverse", True, "spreadsheet", "spreadsheet"),
                ("openById", "upstream", 2, "unknown", True, "script", "spreadsheet"),
                ("boundTo", "downstream", 3, "none", True, "script", "form"),
            },
        )
        self.assertEqual(_edge(brief, "responsesTo")["to"], _edge(brief, "IMPORTRANGE")["to"])
        self.assertEqual(_edge(brief, "openById")["to"], _edge(brief, "IMPORTRANGE")["from"])
        self.assertEqual(_edge(brief, "boundTo")["from"], _edge(brief, "openById")["from"])
        self.assertEqual(
            brief["counts"],
            {
                "nodes": 5,
                "edges": 4,
                "unresolvedEdges": 0,
                "checks": 3,
                "checksOk": 3,
                "checksNotOk": 0,
                "checksMissingNodes": 2,
            },
        )
        self.assertIn("importrange-data-flows-reverse", brief["notes"])
        self.assertIn("boundto-is-not-io", brief["notes"])

        text = inventory_results.format_ai_brief(loaded, SHEET_A)
        self.assertEqual(json.loads(text), brief)
        self.assert_no_raw(text)
        self.assert_no_raw(json.dumps(brief, ensure_ascii=False))

    def test_ai_brief_from_parent_form_switches_direction_twice(self):
        _transport, _result, loaded = self.collect()
        brief = inventory_results.build_ai_brief(loaded, FORM_PARENT)

        self.assertTrue(brief["found"])
        self.assertEqual(
            _signatures(brief),
            {
                ("boundTo", "upstream", 1, "none", True, "script", "form"),
                ("openById", "downstream", 2, "unknown", True, "script", "spreadsheet"),
                ("IMPORTRANGE", "downstream", 3, "reverse", True, "spreadsheet", "spreadsheet"),
                ("responsesTo", "upstream", 4, "forward", True, "form", "spreadsheet"),
            },
        )
        self.assertEqual(_edge(brief, "boundTo")["from"], _edge(brief, "openById")["from"])
        self.assertEqual(_edge(brief, "openById")["to"], _edge(brief, "IMPORTRANGE")["from"])
        self.assertEqual(_edge(brief, "IMPORTRANGE")["to"], _edge(brief, "responsesTo")["to"])
        self.assertEqual(brief["counts"]["nodes"], 5)
        self.assertEqual(brief["counts"]["edges"], 4)
        self.assert_no_raw(json.dumps(brief, ensure_ascii=False))

    def test_ai_brief_depth_limits_the_visited_range(self):
        _transport, _result, loaded = self.collect()

        limited = inventory_results.build_ai_brief(loaded, SHEET_A, max_depth=2)
        self.assertEqual(limited["depthLimit"], 2)
        self.assertTrue(limited["truncated"])
        self.assertEqual(
            _signatures(limited),
            {
                ("responsesTo", "upstream", 1, "forward", True, "form", "spreadsheet"),
                ("IMPORTRANGE", "upstream", 1, "reverse", True, "spreadsheet", "spreadsheet"),
                ("openById", "upstream", 2, "unknown", True, "script", "spreadsheet"),
            },
        )
        self.assertEqual(Counter(node["kind"] for node in limited["nodes"]), {"spreadsheet": 2, "form": 1, "script": 1})
        self.assertEqual(limited["counts"]["checksMissingNodes"], 1)
        self.assert_no_raw(json.dumps(limited, ensure_ascii=False))

        shallow = inventory_results.build_ai_brief(loaded, SHEET_A, max_depth=1)
        self.assertEqual({edge["relation"] for edge in shallow["edges"]}, {"responsesTo", "IMPORTRANGE"})
        self.assertEqual(len(shallow["nodes"]), 3)
        self.assertTrue(shallow["truncated"])

        zero = inventory_results.build_ai_brief(loaded, SHEET_A, max_depth=0)
        self.assertTrue(zero["found"])
        self.assertEqual(len(zero["nodes"]), 1)
        self.assertEqual(zero["edges"], [])
        self.assertTrue(zero["truncated"])

        # 親フォーム起点でも，段数外の回答フォームは範囲に入らない．
        from_parent = inventory_results.build_ai_brief(loaded, FORM_PARENT, max_depth=3)
        self.assertEqual({edge["relation"] for edge in from_parent["edges"]}, {"boundTo", "openById", "IMPORTRANGE"})
        self.assertEqual(
            Counter(node["kind"] for node in from_parent["nodes"]), {"spreadsheet": 2, "form": 1, "script": 1}
        )
        self.assertTrue(from_parent["truncated"])


if __name__ == "__main__":
    unittest.main()
