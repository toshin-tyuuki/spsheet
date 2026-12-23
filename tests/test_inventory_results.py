"""棚卸し結果の閲覧コマンドの合成試験．Googleへは接続しない．"""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import as_person  # noqa: F401
from spsheet_auto import inventory, inventory_results


@contextmanager
def private_dir(folder):
    with patch.object(inventory, "default_inventory_dir", lambda: Path(folder)):
        yield Path(folder)


def result_data(**overrides):
    data = {
        "format_version": inventory.FORMAT_VERSION,
        "generated_at": "2026-12-19T01:02:03Z",
        "source": {"contentFetched": False, "incompleteSearch": False},
        "spreadsheets": [
            {"id": "sheet-a", "name": "Alpha sheet", "driveId": "drive-1", "modifiedTime": "2026-01-01T00:00:00Z"},
            {"id": "sheet-b", "name": "Beta sheet", "driveId": "drive-1", "modifiedTime": "2026-06-01T00:00:00Z"},
            {"id": "sheet-c", "name": "Gamma sheet", "modifiedTime": "2026-12-01T00:00:00Z"},
        ],
        "scriptFiles": [
            {"id": "script-standalone", "name": "Standalone job", "modifiedTime": "2025-01-01T00:00:00Z"},
        ],
        "scriptProjects": [
            {
                "scriptId": "script-bound",
                "title": "Bound job",
                "parentId": "sheet-a",
                "parentKind": "bound",
                "status": "ok",
                "executions": {
                    "metrics": {"error": {"endpoint": "projects.getMetrics", "httpStatus": 403}},
                    "processes": {"sampled": 0},
                },
            },
            {
                "scriptId": "script-missing",
                "title": None,
                "parentId": None,
                "parentKind": "unknown",
                "status": "failed",
                "error": {"endpoint": "projects.get", "httpStatus": 404},
                "executions": {"metrics": None, "processes": None},
            },
        ],
        "summary": {},
    }
    data.update(overrides)
    return data


def linked_data(**overrides):
    data = result_data(
        forms=[
            {
                "id": "form-responses",
                "name": "Responses form",
                "driveId": "drive-1",
                "modifiedTime": "2026-03-01T00:00:00Z",
            },
            {"id": "form-orphan", "name": "Orphan form", "modifiedTime": "2026-04-01T00:00:00Z"},
        ],
        relations=[
            {
                "fromKind": "script",
                "fromId": "script-bound",
                "relation": "boundTo",
                "toKind": "spreadsheet",
                "toId": "sheet-a",
                "resolved": True,
            },
            {
                "fromKind": "form",
                "fromId": "form-responses",
                "relation": "responsesTo",
                "toKind": "spreadsheet",
                "toId": "sheet-b",
                "resolved": True,
            },
            {
                "fromKind": "spreadsheet",
                "fromId": "sheet-b",
                "relation": "IMPORTRANGE",
                "toKind": "spreadsheet",
                "toId": "sheet-c",
                "resolved": True,
            },
            {
                "fromKind": "spreadsheet",
                "fromId": "sheet-c",
                "relation": "IMPORTRANGE",
                "toKind": "spreadsheet",
                "toId": "sheet-a",
                "resolved": True,
            },
            {
                "fromKind": "spreadsheet",
                "fromId": "sheet-a",
                "relation": "IMPORTRANGE",
                "toKind": "spreadsheet",
                "toId": "sheet-c",
                "resolved": True,
            },
            {
                "fromKind": "spreadsheet",
                "fromId": "sheet-b",
                "relation": "IMPORTRANGE",
                "toKind": "spreadsheet",
                "toId": None,
                "resolved": False,
            },
            {
                "fromKind": "form",
                "fromId": "form-orphan",
                "relation": "responsesTo",
                "toKind": "spreadsheet",
                "toId": "sheet-missing",
                "resolved": False,
            },
        ],
        relationChecks=[
            {"kind": "spreadsheet", "id": "sheet-a", "status": "ok"},
            {"kind": "spreadsheet", "id": "sheet-b", "status": "failed"},
            {"kind": "spreadsheet", "id": "sheet-c", "status": "not_checked"},
            {"kind": "script", "id": "script-bound", "status": "ok"},
        ],
        scriptCandidates={
            "candidates": [{"name": "Candidate job", "count": 3}, {"name": "Other job", "count": 1}],
            "truncated": True,
            "status": "partial",
        },
    )
    data.update(overrides)
    return data


def switched_data(**overrides):
    """フォーム→回答先←参照元←GASと向きが切り替わる合成経路．"""
    data = result_data(
        relations=[
            {
                "fromKind": "form",
                "fromId": "form-switch",
                "relation": "responsesTo",
                "toKind": "spreadsheet",
                "toId": "sheet-switch-a",
                "resolved": True,
            },
            {
                "fromKind": "spreadsheet",
                "fromId": "sheet-switch-b",
                "relation": "IMPORTRANGE",
                "toKind": "spreadsheet",
                "toId": "sheet-switch-a",
                "resolved": True,
            },
            {
                "fromKind": "script",
                "fromId": "script-switch",
                "relation": "boundTo",
                "toKind": "spreadsheet",
                "toId": "sheet-switch-b",
                "resolved": True,
            },
            {
                "fromKind": "script",
                "fromId": "script-other",
                "relation": "openById",
                "toKind": "spreadsheet",
                "toId": None,
                "resolved": False,
            },
        ],
        scriptCandidates={
            "candidates": [{"name": "Secret candidate job", "count": 2}],
            "truncated": False,
            "status": "ok",
        },
    )
    data.update(overrides)
    return data


def save(folder, name, data):
    path = Path(folder) / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class InventoryResultsTest(unittest.TestCase):
    def test_listing_shows_newest_first_and_skips_credentials(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20260101T000000Z.json", result_data(generated_at="2026-01-01T00:00:00Z"))
            save(folder, "inventory-20261219T010203Z.json", result_data())
            Path(folder, "credentials.json").write_text("{}", encoding="utf-8")
            Path(folder, "token.json").write_text("{}", encoding="utf-8")
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main([])
            self.assertEqual(code, 0)
            shown = stdout.getvalue()
            self.assertLess(
                shown.index("inventory-20261219T010203Z.json"), shown.index("inventory-20260101T000000Z.json")
            )
            self.assertNotIn("credentials.json", shown)
            self.assertNotIn("token.json", shown)

    def test_the_newest_result_is_the_last_one_saved_whatever_its_name(self):
        with tempfile.TemporaryDirectory() as folder:
            for age, name in ((3, "z-first.json"), (2, "inventory-20261201-000000.json"), (1, "a-last.json")):
                path = Path(folder, name)
                path.write_text("{}", encoding="utf-8")
                os.utime(path, (1_800_000_000 - age, 1_800_000_000 - age))
            names = [path.name for path in inventory_results.result_candidates(folder)]
        self.assertEqual(names, ["a-last.json", "inventory-20261201-000000.json", "z-first.json"])

    def test_summary_shows_drives_oldest_and_failures(self):
        text = inventory_results.summarize_result(result_data())
        self.assertIn("drive-1 2件", text)
        self.assertIn("スプレッドシート　3件", text)
        self.assertIn("Standalone job", text)
        self.assertIn("script-bound", text)
        self.assertIn("script-missing", text)
        self.assertLess(text.index("Standalone job"), text.index("Alpha sheet"))

    def test_search_matches_name_and_id_case_insensitively(self):
        data = result_data()
        by_name = inventory_results.search_result(data, "ALPHA")
        self.assertEqual([entry["id"] for entry in by_name["spreadsheets"]], ["sheet-a"])
        by_project = inventory_results.search_result(data, "script-bound")
        self.assertEqual([entry["scriptId"] for entry in by_project["scriptProjects"]], ["script-bound"])
        self.assertEqual(inventory_results.search_result(data, "存在しない語")["spreadsheets"], [])

    def test_load_result_rejects_wrong_format_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            wrong = save(folder, "inventory-wrong.json", result_data(format_version=999))
            with self.assertRaises(inventory.InventoryError):
                inventory_results.load_result(wrong)
            outside = Path(folder).parent / "outside-result.json"
            outside.write_text("{}", encoding="utf-8")
            try:
                with self.assertRaises(inventory.InventoryError):
                    inventory_results.load_result(outside)
            finally:
                outside.unlink(missing_ok=True)

    def test_loaded_names_cannot_control_the_terminal(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            data = result_data()
            data["spreadsheets"][0]["name"] = "\x1b]0;title\x07A\nB\u202eC\x9b2J"
            path = save(folder, "inventory-20261219T010203Z.json", data)
            shown = inventory_results.summarize_result(inventory_results.load_result(path))
            self.assertIn("?]0;title?A?B?C?2J", shown)
            self.assertNotRegex(shown, r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u202a-\u202e]")

    def test_trace_accepts_unique_name_without_leaking_it_to_brief(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20261219T010203Z.json", linked_data())

            def main(*argv):
                stdout, stderr = StringIO(), StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = inventory_results.main(list(argv))
                return code, stdout.getvalue(), stderr.getvalue()

            self.assertEqual(main("--trace", "alpha"), main("--trace", "Alpha sheet"))
            code, shown, _ = main("--trace", "alpha", "--depth", "1")
            self.assertEqual(code, 0)
            self.assertIn("スクリプト「Bound job」 script-bound --", shown)
            code, shown, errors = main("--trace", "sheet")
            self.assertEqual((code, shown), (1, ""))
            self.assertIn("Beta sheet（ID sheet-b）", errors)

            self.assertEqual(main("--trace", "alpha", "--ai-brief"), main("--trace", "sheet-a", "--ai-brief"))
            code, shown, errors = main("--trace", "sheet", "--ai-brief")
            self.assertEqual((code, shown), (1, ""))
            self.assertNotIn("sheet-b", errors)
            self.assertNotIn("Beta", errors)

    def test_trace_counts_parallel_relations_on_one_line(self):
        relation = {
            "fromKind": "spreadsheet",
            "fromId": "sheet-b",
            "relation": "IMPORTRANGE",
            "toKind": "spreadsheet",
            "toId": "sheet-a",
            "resolved": True,
        }
        relations = [{**relation, "location": {"sheetId": 0, "cell": f"A{row}"}} for row in range(1, 51)]
        shown = inventory_results.format_trace(result_data(relations=relations), "sheet-b")
        self.assertEqual(shown.count("--参照(IMPORTRANGE)-->"), 1)
        self.assertIn("同じ関係 50件", shown)

    def test_main_latest_and_search(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20260101T000000Z.json", result_data(generated_at="2026-01-01T00:00:00Z"))
            save(folder, "inventory-20261219T010203Z.json", result_data())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main(["--latest"])
            self.assertEqual(code, 0)
            self.assertIn("2026-12-19T01:02:03Z", stdout.getvalue())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main(["--search", "alpha"])
            self.assertEqual(code, 0)
            shown = stdout.getvalue()
            self.assertIn("sheet-a", shown)
            self.assertNotIn("sheet-b", shown)

    def test_main_empty_folder_guides_to_inventory(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory_results.main([])
            self.assertEqual(code, 1)
            self.assertIn("spsheet-auto inventory", stdout.getvalue() + stderr.getvalue())

    def test_main_rejects_file_outside_private_dir(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            outside = Path(folder).parent / "outside-result.json"
            outside.write_text(json.dumps(result_data()), encoding="utf-8")
            try:
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory_results.main([str(outside)])
            finally:
                outside.unlink(missing_ok=True)
            self.assertEqual(code, 1)

    def test_summary_shows_forms_relations_checks_and_candidates(self):
        text = inventory_results.summarize_result(linked_data())
        self.assertIn("フォーム　2件", text)
        self.assertIn("関係　7件（解決済み 5件，未解決 2件）", text)
        self.assertIn("未解決の関係:", text)
        self.assertIn("sheet-missing", text)
        self.assertIn("関係の確認　4件（ok 2件，okでない 2件）", text)
        self.assertIn("未処理・失敗の確認:", text)
        self.assertIn("sheet-b（failed）", text)
        self.assertIn("sheet-c（not_checked）", text)
        self.assertIn("確認記録のない関係先:", text)
        self.assertIn("sheet-missing（確認記録なし）", text)
        self.assertIn("実行履歴の未確認GAS候補　2件（status partial，一覧は打ち切られています）", text)
        self.assertIn("Candidate job（3件）", text)

    def test_summary_old_format_marks_relations_unrecorded(self):
        text = inventory_results.summarize_result(result_data())
        self.assertIn("フォーム・関係（未収録）", text)
        self.assertNotIn("未確認GAS候補", text)

    def test_search_includes_forms_relations_and_candidates(self):
        data = linked_data()
        by_form = inventory_results.search_result(data, "Responses form")
        self.assertEqual([entry["id"] for entry in by_form["forms"]], ["form-responses"])
        by_target = inventory_results.search_result(data, "sheet-c")
        touched = {entry["fromId"] for entry in by_target["relations"]}
        self.assertTrue({"sheet-a", "sheet-b", "sheet-c"} <= touched)
        by_candidate = inventory_results.search_result(data, "candidate")
        self.assertEqual([entry["name"] for entry in by_candidate["scriptCandidates"]], ["Candidate job"])
        shown = inventory_results.format_search(data, "Candidate")
        self.assertIn("GAS候補 Candidate job（3件）", shown)
        self.assertNotIn("Other job", shown)

    def test_trace_walks_multiple_hops_and_stops_at_cycle(self):
        result = inventory_results.trace_result(linked_data(), "sheet-a")
        self.assertTrue(result["found"])
        upstream = [
            (hop["node"][1], hop["depth"], hop["repeated"], hop["cycle"])
            for hop in result["hops"]
            if hop["direction"] == "upstream"
        ]
        self.assertIn(("script-bound", 1, False, False), upstream)
        self.assertIn(("sheet-b", 2, False, False), upstream)
        self.assertIn(("form-responses", 3, False, False), upstream)
        # sheet-a→sheet-c と sheet-c→sheet-a は向きが戻る別々の関係であり，
        # 後者だけが真の循環として1回だけ現れる．
        self.assertIn(("sheet-c", 1, True, True), upstream)
        downstream = [
            (hop["node"][1], hop["depth"], hop["repeated"], hop["cycle"])
            for hop in result["hops"]
            if hop["direction"] == "downstream"
        ]
        self.assertEqual(downstream, [("sheet-c", 1, False, False)])
        self.assertEqual(
            [(hop["direction"], hop["node"][1]) for hop in result["hops"] if hop["cycle"]], [("upstream", "sheet-c")]
        )
        # 同じ関係を下流と上流で二重に数えない．木の逆辺も循環扱いしない．
        self.assertEqual(len(result["hops"]), 5)
        self.assertEqual(len({id(hop["edge"]) for hop in result["hops"]}), len(result["hops"]))
        self.assertEqual([hop["depth"] for hop in result["hops"]], sorted(hop["depth"] for hop in result["hops"]))
        self.assertEqual(len(result["unresolved"]), 1)
        shown = inventory_results.format_trace(linked_data(), "sheet-a")
        self.assertIn("上流（起点を参照する側）:", shown)
        self.assertIn("下流（起点が参照する側）:", shown)
        self.assertEqual(shown.count("循環のため展開しません"), 1)
        self.assertNotIn("到達済みのため展開しません", shown)
        self.assertIn("起点の確認:", shown)
        self.assertIn("sheet-a（ok）", shown)
        self.assertIn("未確定の関係（辿れません）:", shown)

    def test_trace_depth_limits_and_unknown_id(self):
        data = linked_data()
        limited = inventory_results.trace_result(data, "sheet-a", max_depth=1)
        self.assertTrue(all(hop["depth"] <= 1 for hop in limited["hops"]))
        self.assertTrue(limited["truncated"])
        self.assertEqual(inventory_results.trace_result(data, "sheet-a", max_depth=0)["hops"], [])
        self.assertIn("段数0のため辿りませんでした", inventory_results.format_trace(data, "sheet-a", max_depth=0))
        unknown = inventory_results.trace_result(data, "no-such-id")
        self.assertFalse(unknown["found"])
        self.assertIn("見つかりませんでした", inventory_results.format_trace(data, "no-such-id"))
        with self.assertRaises(ValueError):
            inventory_results.trace_result(data, "sheet-a", max_depth=-1)

    def test_cycles_match_a_direct_search_of_each_edge(self):
        from random import Random

        random = Random(7)
        for _ in range(60):
            names = [f"s{i}" for i in range(random.randint(2, 7))]
            pairs = [(random.choice(names), random.choice(names)) for _ in range(random.randint(1, 12))]
            relations = [
                {
                    "fromKind": "spreadsheet",
                    "fromId": a,
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": b,
                    "resolved": random.random() < 0.8,
                }
                for a, b in pairs
                if a != b
            ]
            result = inventory_results.trace_result(result_data(relations=relations), names[0])
            for hop in result["hops"]:
                edge, reached = hop["edge"], set()
                pending = [edge["toId"]]
                while pending:
                    node = pending.pop()
                    if node not in reached:
                        reached.add(node)
                        pending += [r["toId"] for r in relations if r["resolved"] and r["fromId"] == node]
                self.assertEqual(hop["cycle"], hop["repeated"] and edge["resolved"] and edge["fromId"] in reached)

    def test_trace_switches_direction_mid_path(self):
        data = switched_data()
        result = inventory_results.trace_result(data, "form-switch")
        self.assertEqual(
            {node[1] for node in result["visited"]},
            {"form-switch", "sheet-switch-a", "sheet-switch-b", "script-switch"},
        )
        self.assertEqual(
            [(hop["depth"], hop["direction"], hop["node"][1], hop["repeated"]) for hop in result["hops"]],
            [
                (1, "downstream", "sheet-switch-a", False),
                (2, "upstream", "sheet-switch-b", False),
                (3, "upstream", "script-switch", False),
            ],
        )
        self.assertEqual(
            [(hop["fromNode"][1], hop["toNode"][1]) for hop in result["hops"]],
            [
                ("form-switch", "sheet-switch-a"),
                ("sheet-switch-b", "sheet-switch-a"),
                ("script-switch", "sheet-switch-b"),
            ],
        )
        self.assertEqual(result["depth_of"][("script", "script-switch")], 3)
        self.assertFalse(result["truncated"])
        # 経路から外れた未解決の関係は範囲外として出さない．
        self.assertEqual(result["unresolved"], [])

        shown = inventory_results.format_trace(data, "form-switch")
        for text in ("form-switch", "sheet-switch-a", "sheet-switch-b", "script-switch"):
            self.assertIn(text, shown)
        self.assertEqual(shown.count("--回答先(responsesTo)-->"), 1)
        self.assertEqual(shown.count("--参照(IMPORTRANGE)-->"), 1)
        self.assertEqual(shown.count("--結び付き(boundTo)-->"), 1)
        self.assertNotIn("script-other", shown)
        self.assertNotIn("openById", shown)
        self.assertNotIn("Secret candidate job", shown)

        # GAS側からも同じ経路を逆向きに辿れる．
        from_gas = inventory_results.trace_result(data, "script-switch")
        self.assertEqual(
            [(hop["depth"], hop["direction"], hop["node"][1]) for hop in from_gas["hops"]],
            [(1, "downstream", "sheet-switch-b"), (2, "downstream", "sheet-switch-a"), (3, "upstream", "form-switch")],
        )

        text = inventory_results.format_ai_brief(data, "form-switch")
        brief = json.loads(text)
        for raw in (
            "form-switch",
            "sheet-switch-a",
            "sheet-switch-b",
            "script-switch",
            "script-other",
            "Secret candidate job",
        ):
            self.assertNotIn(raw, text)
        self.assertEqual(
            [(edge["from"], edge["to"], edge["relation"], edge["traversal"], edge["depth"]) for edge in brief["edges"]],
            [
                ("n1", "n2", "responsesTo", "downstream", 1),
                ("n3", "n2", "IMPORTRANGE", "upstream", 2),
                ("n4", "n3", "boundTo", "upstream", 3),
            ],
        )
        self.assertEqual(brief["counts"]["nodes"], 4)
        self.assertEqual(brief["counts"]["edges"], 3)
        self.assertEqual(brief["counts"]["unresolvedEdges"], 0)
        self.assertNotIn("unresolved-edges-present", brief["notes"])

    def test_trace_preserves_unresolved_only_root(self):
        relation = {
            "fromKind": "spreadsheet",
            "fromId": "sheet-unresolved",
            "relation": "IMPORTRANGE",
            "toKind": "spreadsheet",
            "toId": None,
            "resolved": False,
        }
        data = result_data(
            spreadsheets=[
                {
                    "id": "sheet-unresolved",
                    "name": "Unresolved sheet",
                    "driveId": "drive-1",
                    "modifiedTime": "2026-01-01T00:00:00Z",
                }
            ],
            relations=[relation],
            relationChecks=[{"kind": "spreadsheet", "id": "sheet-unresolved", "status": "ok"}],
        )
        root = ("spreadsheet", "sheet-unresolved")
        result = inventory_results.trace_result(data, "sheet-unresolved")
        self.assertTrue(result["found"])
        self.assertEqual(result["roots"], [root])
        self.assertEqual(result["visited"], {root})
        self.assertEqual(result["depth_of"], {root: 0})
        self.assertEqual(result["hops"], [])
        self.assertEqual(result["unresolved"], [relation])
        self.assertFalse(result["truncated"])

        shown = inventory_results.format_trace(data, "sheet-unresolved")
        self.assertIn("sheet-unresolved", shown)
        self.assertIn("sheet-unresolved（ok）", shown)
        self.assertIn("未確定の関係（辿れません）:", shown)
        self.assertIn("（未解決）", shown)

        brief = inventory_results.build_ai_brief(data, "sheet-unresolved")
        self.assertTrue(brief["found"])
        self.assertEqual(brief["nodes"], [{"ref": "n1", "kind": "spreadsheet"}])
        self.assertEqual(len(brief["edges"]), 1)
        self.assertIsNone(brief["edges"][0]["to"])
        self.assertEqual(brief["edges"][0]["traversal"], "unresolved")
        self.assertEqual(brief["edges"][0]["depth"], 1)
        self.assertEqual(brief["counts"]["checks"], 1)
        self.assertEqual(brief["counts"]["checksOk"], 1)
        self.assertEqual(brief["counts"]["checksNotOk"], 0)
        self.assertEqual(brief["counts"]["checksMissingNodes"], 0)
        self.assertEqual(brief["counts"]["unresolvedEdges"], 1)
        self.assertNotIn("sheet-unresolved", inventory_results.format_ai_brief(data, "sheet-unresolved"))

        limited = inventory_results.trace_result(data, "sheet-unresolved", max_depth=0)
        self.assertEqual(limited["roots"], [root])
        self.assertEqual(limited["visited"], {root})
        self.assertEqual(limited["unresolved"], [])
        self.assertTrue(limited["truncated"])
        limited_brief = inventory_results.build_ai_brief(data, "sheet-unresolved", max_depth=0)
        self.assertEqual(len(limited_brief["nodes"]), 1)
        self.assertEqual(limited_brief["edges"], [])
        self.assertTrue(limited_brief["truncated"])
        self.assertEqual(limited_brief["counts"]["checksOk"], 1)

    def test_trace_includes_unknown_source_unresolved_to_visited(self):
        unknown_to_b = {
            "fromKind": "spreadsheet",
            "fromId": None,
            "relation": "IMPORTRANGE",
            "toKind": "spreadsheet",
            "toId": "sheet-b",
            "resolved": False,
        }
        data = result_data(
            relations=[
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-a",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-b",
                    "resolved": True,
                },
                unknown_to_b,
                # 追跡範囲の外を指す辺と，両端が無い辺は含めない．
                {
                    "fromKind": "spreadsheet",
                    "fromId": None,
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-outside",
                    "resolved": False,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": None,
                    "relation": "reference",
                    "toKind": "spreadsheet",
                    "toId": None,
                    "resolved": False,
                },
            ]
        )
        result = inventory_results.trace_result(data, "sheet-a")
        self.assertTrue(result["found"])
        self.assertEqual(result["unresolved"], [unknown_to_b])
        # 辺はhopにも循環判定にも入れず，架空のノードも作らない．
        self.assertEqual(
            [(hop["direction"], hop["node"][1], hop["cycle"]) for hop in result["hops"]],
            [("downstream", "sheet-b", False)],
        )
        self.assertEqual({node[1] for node in result["visited"]}, {"sheet-a", "sheet-b"})
        shown = inventory_results.format_trace(data, "sheet-a")
        self.assertIn("参照元不明・未解決", shown)
        self.assertIn("sheet-b", shown)
        self.assertNotIn("sheet-outside", shown)
        self.assertNotIn("循環のため展開しません", shown)

        brief = inventory_results.build_ai_brief(data, "sheet-a")
        self.assertEqual(brief["counts"]["nodes"], 2)
        self.assertEqual(brief["counts"]["edges"], 2)
        self.assertEqual(brief["counts"]["unresolvedEdges"], 1)
        unresolved_brief = brief["edges"][-1]
        self.assertIsNone(unresolved_brief["from"])
        self.assertEqual(unresolved_brief["to"], brief["edges"][0]["to"])
        self.assertEqual(unresolved_brief["relation"], "IMPORTRANGE")
        self.assertEqual(unresolved_brief["traversal"], "unresolved")
        self.assertEqual(unresolved_brief["depth"], 2)
        self.assertFalse(unresolved_brief["resolved"])
        text = inventory_results.format_ai_brief(data, "sheet-a")
        for raw in ("sheet-a", "sheet-b", "sheet-outside"):
            self.assertNotIn(raw, text)
        self.assertIn("unresolved-edges-present", brief["notes"])

        # 参照先が段数上限ちょうどの位置にある場合は含めず，打ち切りを示す．
        limited = inventory_results.trace_result(data, "sheet-a", max_depth=1)
        self.assertEqual(limited["unresolved"], [])
        self.assertTrue(limited["truncated"])
        limited_brief = inventory_results.build_ai_brief(data, "sheet-a", max_depth=1)
        self.assertTrue(limited_brief["truncated"])
        self.assertEqual(limited_brief["counts"]["unresolvedEdges"], 0)

        # 参照先そのものを起点にしても，段数1で含める．
        direct = inventory_results.trace_result(data, "sheet-b", max_depth=1)
        self.assertEqual(direct["unresolved"], [unknown_to_b])

    def test_trace_preserves_isolated_root_check_status(self):
        for status, ok in (("failed", 0), ("not_processed", 0), ("ok", 1)):
            with self.subTest(status=status):
                data = result_data(
                    spreadsheets=[
                        {
                            "id": "sheet-iso",
                            "name": "Isolated sheet",
                            "driveId": "drive-1",
                            "modifiedTime": "2026-01-01T00:00:00Z",
                        }
                    ],
                    relations=[],
                    relationChecks=[{"kind": "spreadsheet", "id": "sheet-iso", "status": status}],
                )
                root = ("spreadsheet", "sheet-iso")
                result = inventory_results.trace_result(data, "sheet-iso")
                self.assertTrue(result["found"])
                self.assertEqual(result["roots"], [root])
                self.assertEqual(result["visited"], {root})
                self.assertEqual(result["hops"], [])
                self.assertEqual(result["unresolved"], [])
                self.assertFalse(result["truncated"])

                shown = inventory_results.format_trace(data, "sheet-iso")
                self.assertIn(f"sheet-iso（{status}）", shown)
                self.assertIn("- なし", shown)

                brief = inventory_results.build_ai_brief(data, "sheet-iso")
                self.assertEqual(brief["nodes"], [{"ref": "n1", "kind": "spreadsheet"}])
                self.assertEqual(brief["edges"], [])
                self.assertEqual(brief["counts"]["checks"], 1)
                self.assertEqual(brief["counts"]["checksOk"], ok)
                self.assertEqual(brief["counts"]["checksNotOk"], 1 - ok)
                self.assertEqual(brief["counts"]["checksMissingNodes"], 0)

                zero = inventory_results.trace_result(data, "sheet-iso", max_depth=0)
                self.assertEqual(zero["roots"], [root])
                self.assertEqual(zero["visited"], {root})
                self.assertFalse(zero["truncated"])
                self.assertEqual(len(inventory_results.build_ai_brief(data, "sheet-iso", max_depth=0)["nodes"]), 1)

    def test_trace_preserves_relation_check_only_root(self):
        data = result_data(
            relations=[], relationChecks=[{"kind": "script", "id": "script-check-only", "status": "failed"}]
        )
        root = ("script", "script-check-only")
        result = inventory_results.trace_result(data, "script-check-only")
        self.assertTrue(result["found"])
        self.assertEqual(result["roots"], [root])
        self.assertEqual(result["visited"], {root})
        self.assertEqual(result["hops"], [])
        self.assertFalse(result["truncated"])

        shown = inventory_results.format_trace(data, "script-check-only")
        self.assertIn("script-check-only（failed）", shown)

        brief = inventory_results.build_ai_brief(data, "script-check-only")
        self.assertEqual(brief["nodes"], [{"ref": "n1", "kind": "script"}])
        self.assertEqual(brief["edges"], [])
        self.assertEqual(brief["counts"]["checks"], 1)
        self.assertEqual(brief["counts"]["checksOk"], 0)
        self.assertEqual(brief["counts"]["checksNotOk"], 1)
        self.assertEqual(brief["counts"]["checksMissingNodes"], 0)
        self.assertNotIn("script-check-only", json.dumps(brief))

    def test_trace_parallel_same_direction_edges_are_not_cycle(self):
        data = result_data(
            relations=[
                {
                    "fromKind": "script",
                    "fromId": "script-gas",
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": "sheet-target",
                    "resolved": True,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-gas",
                    "relation": "readCandidate",
                    "toKind": "spreadsheet",
                    "toId": "sheet-target",
                    "resolved": True,
                },
            ]
        )
        result = inventory_results.trace_result(data, "script-gas")
        self.assertEqual(
            [
                (hop["edge"]["relation"], hop["node"][1], hop["depth"], hop["repeated"], hop["cycle"])
                for hop in result["hops"]
            ],
            [("openById", "sheet-target", 1, False, False), ("readCandidate", "sheet-target", 1, True, False)],
        )

        shown = inventory_results.format_trace(data, "script-gas")
        self.assertIn("--読み込み候補(readCandidate)-->", shown)
        self.assertIn("到達済みのため展開しません", shown)
        self.assertNotIn("循環のため展開しません", shown)

        brief = inventory_results.build_ai_brief(data, "script-gas")
        self.assertEqual(brief["counts"]["nodes"], 2)
        self.assertEqual(brief["counts"]["edges"], 2)
        self.assertEqual({edge["relation"] for edge in brief["edges"]}, {"openById", "readCandidate"})
        self.assertEqual(len({edge["to"] for edge in brief["edges"]}), 1)
        self.assertNotIn("script-gas", inventory_results.format_ai_brief(data, "script-gas"))
        self.assertNotIn("sheet-target", inventory_results.format_ai_brief(data, "script-gas"))

        from_sheet = inventory_results.trace_result(data, "sheet-target")
        self.assertEqual(
            [
                (hop["direction"], hop["edge"]["relation"], hop["node"][1], hop["repeated"], hop["cycle"])
                for hop in from_sheet["hops"]
            ],
            [
                ("upstream", "openById", "script-gas", False, False),
                ("upstream", "readCandidate", "script-gas", True, False),
            ],
        )
        sheet_shown = inventory_results.format_trace(data, "sheet-target")
        self.assertIn("到達済みのため展開しません", sheet_shown)
        self.assertNotIn("循環のため展開しません", sheet_shown)

    def test_trace_merge_edges_are_not_cycle(self):
        data = result_data(
            relations=[
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-root",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-left",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-root",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-right",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-left",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-merged",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-right",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-merged",
                    "resolved": True,
                },
            ]
        )
        result = inventory_results.trace_result(data, "sheet-root")
        self.assertEqual(
            [
                (hop["fromNode"][1], hop["node"][1], hop["depth"], hop["repeated"], hop["cycle"])
                for hop in result["hops"]
            ],
            [
                ("sheet-root", "sheet-left", 1, False, False),
                ("sheet-root", "sheet-right", 1, False, False),
                ("sheet-left", "sheet-merged", 2, False, False),
                ("sheet-right", "sheet-merged", 2, True, False),
            ],
        )

        shown = inventory_results.format_trace(data, "sheet-root")
        self.assertIn("到達済みのため展開しません", shown)
        self.assertNotIn("循環のため展開しません", shown)

        brief = inventory_results.build_ai_brief(data, "sheet-root")
        self.assertEqual(brief["counts"]["nodes"], 4)
        self.assertEqual(brief["counts"]["edges"], 4)

    def test_trace_directed_ring_is_cycle(self):
        data = result_data(
            relations=[
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-a",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-b",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-b",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-c",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-c",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-a",
                    "resolved": True,
                },
            ]
        )
        result = inventory_results.trace_result(data, "sheet-a")
        self.assertEqual(
            [
                (hop["fromNode"][1], hop["toNode"][1], hop["node"][1], hop["repeated"], hop["cycle"])
                for hop in result["hops"]
            ],
            [
                ("sheet-a", "sheet-b", "sheet-b", False, False),
                ("sheet-c", "sheet-a", "sheet-c", False, False),
                ("sheet-b", "sheet-c", "sheet-c", True, True),
            ],
        )

        shown = inventory_results.format_trace(data, "sheet-a")
        self.assertEqual(shown.count("循環のため展開しません"), 1)
        self.assertNotIn("到達済みのため展開しません", shown)

    def test_trace_same_book_tab_reference_is_not_cycle(self):
        # 同一ブック内の別タブへの参照はブック単位では自己参照に見えるが，
        # 別タブへの参照であり循環ではない．位置でタブが特定できない
        # 構造JSON由来の参照も同じブック内の参照として扱う．
        data = result_data(
            relations=[
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-a",
                    "relation": "reference",
                    "toKind": "spreadsheet",
                    "toId": "sheet-a",
                    "resolved": True,
                    "location": {"sheetId": 7, "cell": "A1", "targetSheetId": 9},
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-a",
                    "relation": "reference",
                    "toKind": "spreadsheet",
                    "toId": "sheet-a",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-a",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-a",
                    "resolved": True,
                },
            ]
        )
        result = inventory_results.trace_result(data, "sheet-a")
        self.assertEqual(
            [
                (hop["edge"]["relation"], hop["node"][1], hop["depth"], hop["repeated"], hop["cycle"])
                for hop in result["hops"]
            ],
            [
                ("IMPORTRANGE", "sheet-a", 1, True, True),
                ("reference", "sheet-a", 1, True, False),
                ("reference", "sheet-a", 1, True, False),
            ],
        )

        shown = inventory_results.format_trace(data, "sheet-a")
        # 本当に自分を指すIMPORTRANGEだけが循環であり，別タブ参照は循環としない．
        self.assertEqual(shown.count("循環のため展開しません"), 1)
        self.assertEqual(shown.count("到達済みのため展開しません"), 1)
        self.assertEqual(shown.count("同じ関係 2件"), 1)

        brief = inventory_results.build_ai_brief(data, "sheet-a")
        self.assertEqual(brief["counts"]["nodes"], 1)
        self.assertEqual(brief["counts"]["edges"], 2)

    def test_trace_truncated_only_when_unexplored_edge_remains(self):
        leaf = result_data(
            relations=[
                {
                    "fromKind": "form",
                    "fromId": "form-leaf",
                    "relation": "responsesTo",
                    "toKind": "spreadsheet",
                    "toId": "sheet-leaf",
                    "resolved": True,
                }
            ]
        )
        result = inventory_results.trace_result(leaf, "form-leaf", max_depth=1)
        self.assertFalse(result["truncated"])
        self.assertNotIn(
            "段数の上限で打ち切られています", inventory_results.format_trace(leaf, "form-leaf", max_depth=1)
        )
        self.assertFalse(inventory_results.build_ai_brief(leaf, "form-leaf", max_depth=1)["truncated"])
        self.assertTrue(inventory_results.trace_result(leaf, "form-leaf", max_depth=0)["truncated"])
        self.assertFalse(inventory_results.trace_result(result_data(), "sheet-a", max_depth=0)["truncated"])

        chain = result_data(
            relations=[
                {
                    "fromKind": "form",
                    "fromId": "form-chain",
                    "relation": "responsesTo",
                    "toKind": "spreadsheet",
                    "toId": "sheet-chain-a",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-chain-b",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": "sheet-chain-a",
                    "resolved": True,
                },
            ]
        )
        limited = inventory_results.trace_result(chain, "form-chain", max_depth=1)
        self.assertTrue(limited["truncated"])
        self.assertEqual({node[1] for node in limited["visited"]}, {"form-chain", "sheet-chain-a"})
        self.assertIn(
            "段数の上限で打ち切られています", inventory_results.format_trace(chain, "form-chain", max_depth=1)
        )
        brief = inventory_results.build_ai_brief(chain, "form-chain", max_depth=1)
        self.assertTrue(brief["truncated"])
        self.assertEqual(brief["counts"]["nodes"], 2)
        self.assertEqual(brief["counts"]["edges"], 1)

    def test_trace_omits_unresolved_beyond_depth_but_marks_truncated(self):
        data = result_data(
            relations=[
                {
                    "fromKind": "form",
                    "fromId": "form-open",
                    "relation": "responsesTo",
                    "toKind": "spreadsheet",
                    "toId": "sheet-open",
                    "resolved": True,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": "sheet-open",
                    "relation": "IMPORTRANGE",
                    "toKind": "spreadsheet",
                    "toId": None,
                    "resolved": False,
                },
            ]
        )
        limited = inventory_results.trace_result(data, "form-open", max_depth=1)
        self.assertEqual(limited["unresolved"], [])
        self.assertTrue(limited["truncated"])
        shown = inventory_results.format_trace(data, "form-open", max_depth=1)
        self.assertNotIn("未確定の関係", shown)
        self.assertNotIn("（未解決）", shown)
        brief = inventory_results.build_ai_brief(data, "form-open", max_depth=1)
        self.assertTrue(brief["truncated"])
        self.assertEqual(brief["counts"]["edges"], 1)
        self.assertEqual(brief["counts"]["unresolvedEdges"], 0)
        self.assertNotIn("unresolved-edges-present", brief["notes"])

        within = inventory_results.trace_result(data, "form-open", max_depth=2)
        self.assertEqual(len(within["unresolved"]), 1)
        self.assertFalse(within["truncated"])
        self.assertIn("未確定の関係（辿れません）:", inventory_results.format_trace(data, "form-open", max_depth=2))
        brief = inventory_results.build_ai_brief(data, "form-open", max_depth=2)
        self.assertFalse(brief["truncated"])
        self.assertEqual(brief["counts"]["unresolvedEdges"], 1)
        self.assertEqual(brief["edges"][-1]["traversal"], "unresolved")
        self.assertEqual(brief["edges"][-1]["depth"], 2)
        self.assertIsNone(brief["edges"][-1]["to"])

    def test_main_trace_depth_and_rejections(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20261219T010203Z.json", linked_data())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main(["--trace", "sheet-a", "--depth", "1"])
            self.assertEqual(code, 0)
            shown = stdout.getvalue()
            self.assertIn("script-bound", shown)
            self.assertNotIn("form-responses", shown)
            for argv in (
                ["--trace", "sheet-a", "--search", "x"],
                ["--trace", "sheet-a", "--depth", "-1"],
                ["--depth", "1"],
                ["--ai-brief"],
            ):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(inventory_results.main(argv), 1, argv)

    def test_main_listing_shows_linked_counts(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20261219T010203Z.json", linked_data())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main([])
            self.assertEqual(code, 0)
            self.assertIn("フォーム 2件", stdout.getvalue())
            self.assertIn("関係 7件（未解決 2件）", stdout.getvalue())

    def test_ai_brief_is_pure_anonymous_json(self):
        text = inventory_results.format_ai_brief(linked_data(), "sheet-a")
        brief = json.loads(text)
        self.assertEqual(brief["format"], "spsheet-inventory-ai-brief-v1")
        self.assertTrue(brief["found"])
        for raw in (
            "sheet-a",
            "sheet-b",
            "sheet-c",
            "script-bound",
            "form-responses",
            "Responses form",
            "Bound job",
            "Candidate job",
            "Other job",
            "drive-1",
        ):
            self.assertNotIn(raw, text)
        self.assertTrue(all(node["kind"] in {"script", "form", "spreadsheet", "unknown"} for node in brief["nodes"]))
        self.assertTrue(
            all(edge["relation"] in {"boundTo", "responsesTo", "IMPORTRANGE", "other"} for edge in brief["edges"])
        )
        self.assertTrue(all(edge["traversal"] in {"upstream", "downstream", "unresolved"} for edge in brief["edges"]))
        self.assertTrue(all(edge["dataFlow"] in {"forward", "reverse", "none", "unknown"} for edge in brief["edges"]))
        relations = {edge["relation"] for edge in brief["edges"]}
        self.assertIn("IMPORTRANGE", relations)
        self.assertIn("boundTo", relations)
        self.assertIn("importrange-data-flows-reverse", brief["notes"])
        self.assertIn("boundto-is-not-io", brief["notes"])
        self.assertEqual(brief["counts"]["checks"], 4)
        self.assertEqual(brief["counts"]["checksOk"], 2)
        self.assertEqual(brief["counts"]["checksNotOk"], 2)
        self.assertEqual(brief["counts"]["checksMissingNodes"], 1)
        self.assertGreaterEqual(brief["counts"]["unresolvedEdges"], 1)

    def test_ai_brief_main_outputs_only_json_and_rejects_mixing(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20261219T010203Z.json", linked_data())
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main(["--trace", "sheet-a", "--ai-brief"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout.getvalue())["format"], "spsheet-inventory-ai-brief-v1")
            stdout, stderr = StringIO(), StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = inventory_results.main(["--trace", "sheet-a", "--ai-brief", "--search", "x"])
            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")
            stdout = StringIO()
            with redirect_stdout(stdout), redirect_stderr(StringIO()):
                code = inventory_results.main(["--trace", "missing-id", "--ai-brief"])
            self.assertEqual(code, 1)
            brief = json.loads(stdout.getvalue())
            self.assertFalse(brief["found"])
            self.assertEqual(brief["nodes"], [])

    def test_ai_brief_never_leaks_malicious_strings(self):
        marker = "LEAKME_SECRET_9"
        data = result_data(
            spreadsheets=[
                {"id": f"{marker}-sheet", "name": f'=IMPORTRANGE("{marker}")', "modifiedTime": "2026-01-01T00:00:00Z"}
            ],
            forms=[
                {"id": f"{marker}-form", "name": f"C:\\Users\\{marker}\\secret", "modifiedTime": "2026-01-01T00:00:00Z"}
            ],
            relations=[
                {
                    "fromKind": f"script{marker}",
                    "fromId": f"{marker}-gas",
                    "relation": f"boundTo{marker}",
                    "toKind": "spreadsheet",
                    "toId": f"{marker}-sheet",
                    "resolved": True,
                },
                {
                    "fromKind": "form",
                    "fromId": f"{marker}-form",
                    "relation": "responsesTo",
                    "toKind": f"spreadsheet{marker}",
                    "toId": f"{marker}-sheet",
                    "resolved": False,
                },
                {
                    "fromKind": "spreadsheet",
                    "fromId": f"{marker}-sheet",
                    "relation": f"IMPORTRANGE {marker}",
                    "toKind": "spreadsheet",
                    "toId": None,
                    "resolved": False,
                },
            ],
            relationChecks=[{"kind": f"x{marker}", "id": f"{marker}-sheet", "status": f"ok {marker}"}],
            scriptCandidates={
                "candidates": [{"name": f"{marker}-candidate", "count": 7}],
                "truncated": False,
                "status": "ok",
            },
        )
        text = inventory_results.format_ai_brief(data, f"{marker}-sheet")
        self.assertNotIn(marker, text)
        self.assertNotIn(marker.casefold(), text.casefold())
        brief = json.loads(text)
        self.assertIn("unknown", {node["kind"] for node in brief["nodes"]})
        self.assertIn("other", {edge["relation"] for edge in brief["edges"]})
        # 通常の要約・検索は候補名を確認できる（除外されるのはブリーフだけ）．
        self.assertIn(f"{marker}-candidate", inventory_results.summarize_result(data))
        self.assertIn(f"{marker}-candidate", inventory_results.format_search(data, marker))

    def test_trace_static_gas_reference_is_not_treated_as_io(self):
        data = result_data(
            relations=[
                {
                    "fromKind": "script",
                    "fromId": "script-bound",
                    "relation": "openById",
                    "toKind": "spreadsheet",
                    "toId": "sheet-a",
                    "resolved": True,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-bound",
                    "relation": "library",
                    "toKind": "script",
                    "toId": "script-standalone",
                    "resolved": True,
                },
            ]
        )
        shown = inventory_results.format_trace(data, "script-bound")
        self.assertIn("データの向きは分かりません", shown)
        brief = inventory_results.build_ai_brief(data, "script-bound")
        by_relation = {edge["relation"]: edge for edge in brief["edges"]}
        self.assertEqual(by_relation["openById"]["dataFlow"], "unknown")
        self.assertEqual(by_relation["library"]["dataFlow"], "unknown")

    def test_read_write_candidates_show_estimated_direction(self):
        imports = [
            {
                "fromKind": "spreadsheet",
                "fromId": "sheet-a",
                "relation": name,
                "toKind": "unknown",
                "toId": None,
                "resolved": False,
            }
            for name in ("IMPORTXML", "IMPORTHTML", "IMPORTDATA", "IMPORTFEED")
        ]
        data = result_data(
            relations=[
                {
                    "fromKind": "script",
                    "fromId": "script-cand",
                    "relation": "readCandidate",
                    "toKind": "spreadsheet",
                    "toId": "sheet-a",
                    "resolved": True,
                },
                {
                    "fromKind": "script",
                    "fromId": "script-cand",
                    "relation": "writeCandidate",
                    "toKind": "spreadsheet",
                    "toId": "sheet-b",
                    "resolved": True,
                },
                *imports,
            ]
        )
        shown = inventory_results.format_trace(data, "script-cand")
        self.assertIn("--読み込み候補(readCandidate)-->", shown)
        self.assertIn("--書き込み候補(writeCandidate)-->", shown)
        self.assertIn("GASが対象から読む候補です", shown)
        self.assertIn("GASが対象へ書き込む候補です", shown)

        brief = inventory_results.build_ai_brief(data, "script-cand")
        by_relation = {edge["relation"]: edge for edge in brief["edges"]}
        self.assertEqual(by_relation["readCandidate"]["dataFlow"], "reverse")
        self.assertEqual(by_relation["writeCandidate"]["dataFlow"], "forward")
        self.assertIn("readcandidate-target-to-gas-if-run", brief["notes"])
        self.assertIn("writecandidate-gas-to-target-if-run", brief["notes"])
        for name in ("IMPORTXML", "IMPORTHTML", "IMPORTDATA", "IMPORTFEED"):
            self.assertEqual(by_relation[name]["dataFlow"], "unknown")
            self.assertIsNone(by_relation[name]["to"])
        self.assertEqual(brief["counts"]["unresolvedEdges"], 4)
        text = inventory_results.format_ai_brief(data, "script-cand")
        for raw in ("script-cand", "sheet-a", "sheet-b"):
            self.assertNotIn(raw, text)

    def test_broken_result_is_reported_in_listing(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            Path(folder, "inventory-broken.json").write_text("{broken", encoding="utf-8")
            stdout = StringIO()
            with redirect_stdout(stdout):
                code = inventory_results.main([])
            self.assertEqual(code, 0)
            self.assertIn("inventory-broken.json", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
