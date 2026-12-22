import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from spsheet_get import check, compact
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
