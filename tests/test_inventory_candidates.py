"""実行履歴からのGAS候補収集の合成モック試験．Googleへは接続しない．"""

import json
import unittest

from spsheet_auto import inventory_candidates

SECRET = "synthetic-secret-canary"
URL = "https://script.googleapis.com/v1/processes"
FIELDS = "nextPageToken,processes(projectName)"


class FakeTransport:
    """応答（または例外）を順に返す．消費しなかった応答が残ることも確認できる．"""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def get_json(self, url, params):
        self.calls.append((url, dict(params)))
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def page(names, token=None):
    result = {"processes": [{"projectName": name} for name in names]}
    if token is not None:
        result["nextPageToken"] = token
    return result


class CollectCandidatesTest(unittest.TestCase):
    def collect(self, transport, pages=3):
        return inventory_candidates.collect_candidates(transport, pages)

    def test_counts_across_pages_params_and_no_other_info(self):
        transport = FakeTransport(
            [
                {
                    "processes": [
                        {"projectName": "Alpha", "scriptId": SECRET, "functionName": SECRET},
                        {"projectName": "Beta", "projectId": SECRET},
                        {"projectName": "Alpha"},
                    ],
                    "nextPageToken": "tok-1",
                },
                page(["Beta", "Gamma"]),
            ]
        )
        result = self.collect(transport, pages=3)
        # 件数の降順，同件数は名前の昇順．
        self.assertEqual(
            result,
            {
                "candidates": [
                    {"name": "Alpha", "count": 2},
                    {"name": "Beta", "count": 2},
                    {"name": "Gamma", "count": 1},
                ],
                "truncated": False,
                "status": "ok",
            },
        )
        self.assertEqual(
            transport.calls,
            [
                (URL, {"fields": FIELDS, "pageSize": "50"}),
                (URL, {"fields": FIELDS, "pageSize": "50", "pageToken": "tok-1"}),
            ],
        )
        self.assertNotIn(SECRET, json.dumps(result))

    def test_page_limit_truncates_cleanly(self):
        transport = FakeTransport([page(["Alpha"], "tok-1"), page(["Beta"])])
        result = self.collect(transport, pages=1)
        self.assertEqual(result, {"candidates": [{"name": "Alpha", "count": 1}], "truncated": True, "status": "ok"})
        self.assertEqual(len(transport.calls), 1)  # 上限を超えて取得しない．

    def test_empty_and_blank_token_pages_complete(self):
        for response in ({}, {"processes": []}, {"nextPageToken": ""}):
            with self.subTest(response=response):
                transport = FakeTransport([response, page(["Never"])])
                self.assertEqual(self.collect(transport), {"candidates": [], "truncated": False, "status": "ok"})
                self.assertEqual(len(transport.calls), 1)

    def test_self_cycle_stops_without_refetch_or_double_count(self):
        transport = FakeTransport(
            [
                page(["Alpha"], "tok-1"),
                page(["Alpha", "Beta"], "tok-1"),  # 同じトークンが戻る循環．
                page(["Gamma"]),
            ]
        )
        result = self.collect(transport, pages=10)
        self.assertEqual(
            result,
            {
                "candidates": [{"name": "Alpha", "count": 2}, {"name": "Beta", "count": 1}],
                "truncated": True,
                "status": "partial",
            },
        )
        self.assertEqual([call[1].get("pageToken") for call in transport.calls], [None, "tok-1"])
        self.assertEqual(len(transport.outcomes), 1)  # 循環後に再取得しない．

    def test_long_cycle_stops(self):
        transport = FakeTransport(
            [
                page(["Alpha"], "tok-1"),
                page(["Beta"], "tok-2"),
                page(["Gamma"], "tok-1"),  # 既に使ったトークンへ戻る．
                page(["Delta"]),
            ]
        )
        result = self.collect(transport, pages=10)
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["truncated"])
        self.assertEqual(len(transport.calls), 3)
        self.assertNotIn("Delta", json.dumps(result))

    def test_first_page_failure_is_failed_without_leaking_reason(self):
        transport = FakeTransport([RuntimeError(SECRET)])
        result = self.collect(transport)
        self.assertEqual(result, {"candidates": [], "truncated": False, "status": "failed"})
        self.assertNotIn(SECRET, json.dumps(result))

    def test_later_failure_is_partial_and_keeps_candidates(self):
        transport = FakeTransport([page(["Alpha", "Alpha"], "tok-1"), RuntimeError(SECRET)])
        result = self.collect(transport)
        self.assertEqual(
            result, {"candidates": [{"name": "Alpha", "count": 2}], "truncated": True, "status": "partial"}
        )
        self.assertNotIn(SECRET, json.dumps(result))

    def test_empty_first_page_then_failure_is_partial(self):
        transport = FakeTransport([page([], "tok-1"), RuntimeError(SECRET)])
        result = self.collect(transport)
        self.assertEqual(result, {"candidates": [], "truncated": True, "status": "partial"})

    def test_invalid_first_pages_are_failed(self):
        bad_responses = [
            ["not-a-dict"],
            "not-a-dict",
            {"processes": {"Alpha": 1}},
            {"processes": "Alpha"},
            {"processes": [{"projectName": "Alpha"}], "nextPageToken": 123},
            {"processes": [{"projectName": "Alpha"}], "nextPageToken": ["tok-1"]},
            {"error": {"message": SECRET}},
        ]
        for response in bad_responses:
            with self.subTest(response=type(response).__name__):
                transport = FakeTransport([response])
                result = self.collect(transport)
                # 不正なページは数えず，最初ならfailed，内容も残さない．
                self.assertEqual(result, {"candidates": [], "truncated": False, "status": "failed"})
                self.assertNotIn(SECRET, json.dumps(result))

    def test_invalid_later_page_is_partial(self):
        transport = FakeTransport(
            [
                page(["Alpha"], "tok-1"),
                {"processes": [{"projectName": "Beta"}], "nextPageToken": 7},
            ]
        )
        result = self.collect(transport)
        self.assertEqual(
            result, {"candidates": [{"name": "Alpha", "count": 1}], "truncated": True, "status": "partial"}
        )

    def test_malformed_entries_skipped_and_other_fields_not_kept(self):
        transport = FakeTransport(
            [
                {
                    "processes": [
                        {"projectName": "Alpha", "scriptId": SECRET, "startTime": SECRET},
                        {"projectName": "Alpha"},
                        {},
                        {"projectName": ""},
                        {"projectName": None},
                        {"projectName": 12345},
                        {"projectName": ["Alpha"]},
                        "not-a-dict",
                        None,
                    ]
                }
            ]
        )
        result = self.collect(transport)
        self.assertEqual(result, {"candidates": [{"name": "Alpha", "count": 2}], "truncated": False, "status": "ok"})
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn("12345", json.dumps(result))

    def test_invalid_pages_never_calls_transport(self):
        for pages in (0, -1, None, "2", 2.0, True):
            with self.subTest(pages=repr(pages)):
                transport = FakeTransport([page(["Alpha"])])
                self.assertEqual(
                    self.collect(transport, pages=pages), {"candidates": [], "truncated": False, "status": "failed"}
                )
                self.assertEqual(transport.calls, [])

    def test_missing_get_json_is_failed(self):
        for transport in (object(), None, "transport"):
            with self.subTest(transport=type(transport).__name__):
                self.assertEqual(self.collect(transport), {"candidates": [], "truncated": False, "status": "failed"})

    def test_result_shape_only_contract_keys(self):
        transport = FakeTransport([page(["Alpha"])])
        result = self.collect(transport)
        self.assertEqual(set(result), {"candidates", "truncated", "status"})
        self.assertEqual([set(row) for row in result["candidates"]], [{"name", "count"}])


if __name__ == "__main__":
    unittest.main()
