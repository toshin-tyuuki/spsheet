"""Credentials are hidden in every document that shares its text as written. All data is synthetic."""

import argparse
import json
import unittest
from unittest.mock import patch

from spsheet_get import structure
from spsheet_get.redact import Pseudonyms
from spsheet_get.secret_text import Cleaner
from spsheet_write.changes import ReviewError, plan_from_obj

from benchmarks.structure_fixture import CHILD_ID, ROOT_ID, SyntheticClient

SECRET = "xoxb-" + "123456789012-synthetic"
RANDOM = "q7Zt9Lw2Xc4Vb8Nm1Kp5Rd3"
BOOK = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdefg"
LONG = "=A1+B2+C3+D4+E5+F6+G7+H8+J9+K10+L11"


class SecretTextTest(unittest.TestCase):
    def clean(self, value):
        return Cleaner(Pseudonyms(b"k" * 32), {BOOK})(value)

    def test_a_formula_keeps_its_code_and_hides_the_credentials_written_in_it(self):
        for kept in (
            LONG,
            "=tax2026+rate_b3+cost_c4+D5+E6",
            f'=IMPORTRANGE("{BOOK}","売上!A1:B2")',
            f'=IMPORTRANGE("https://docs.google.com/spreadsheets/d/{BOOK}/edit#gid=0","A1")',
            '=HYPERLINK("https://example.test/a?page=2","詳細")',
        ):
            with self.subTest(kept):
                self.assertEqual(self.clean(kept), kept)
        for hidden in (SECRET, RANDOM):
            for value in (
                f'=IMPORTDATA("https://example.test/{hidden}/x")',
                f'{LONG}&"{hidden}"',
                f"{LONG}+'{hidden}'!A1",
                f"={hidden}",  # not a formula: whether it can be read as one does not matter
                f"= {hidden} は秘密",
                f"設定 {hidden}",
            ):
                with self.subTest(value):
                    shown = self.clean(value)
                    self.assertNotIn(hidden, shown)
                    self.assertIn("〈秘密〉", shown)
        self.assertTrue(self.clean(f'{LONG}&"{RANDOM}"').startswith(LONG))

    def test_a_credential_is_hidden_whole_and_the_text_after_it_stays(self):
        bearer = "Bearer " + "Ab3dEf5h." + RANDOM + ".Jk7mNp9q"
        # A tab name or an omitted ID inside it does not split it.
        for inside in ({}, {"titles": (RANDOM,)}, {"titles": (f"一覧 {RANDOM}",)}, {"omitted": (RANDOM,)}):
            with self.subTest(inside=inside):
                clean = Cleaner(Pseudonyms(b"k" * 32), (), **inside)
                self.assertEqual((clean(f"認証 {bearer}"), clean.name(bearer)), ("認証 〈秘密〉", "〈秘密〉"))
        hook = "https://hooks.slack.com/services/T000/B000/abc"
        self.assertEqual(self.clean(f'=HYPERLINK("{hook}",B2)'), '=HYPERLINK("〈秘密〉",B2)')
        shown = self.clean('=IF(A1="","",IMPORTDATA("' + "https://user:pw@example.test/x.csv" + '"))')
        self.assertEqual(shown, '=IF(A1="","",IMPORTDATA("〈秘密〉"))')

    def test_a_long_name_stays_unless_it_has_the_form_of_a_known_credential(self):
        tab = "backup_20261223_master"
        clean = Cleaner(Pseudonyms(b"k" * 32), (), titles=(tab, SECRET, None))
        for kept in (tab, f"'{tab}'!A1", f"=SUM({tab}!A1:A9)", f"{LONG}+{tab}!A1", f'=INDIRECT("{tab}!A1")'):
            with self.subTest(kept):
                self.assertEqual(clean(kept), kept)
        for hidden in (SECRET, f"{tab}x9Q", f"{RANDOM}{tab}"):  # a name inside a longer text does not excuse it
            with self.subTest(hidden):
                self.assertEqual(clean(hidden), "〈秘密〉")
        self.assertEqual(clean.name("Math/Shift2026/ReturnForms"), "Math/Shift2026/ReturnForms")
        self.assertEqual(clean.name(f"台帳 {SECRET}"), "台帳 〈秘密〉")

    def test_ordinary_words_that_resemble_a_credential_stay(self):
        names = (
            "Basic Vocabulary",
            "Basic English2026",
            "Basic EnglishGrammar_2026-12",
            "BASIC OPERATIONS",
            "Token Economy2026",
            "task-management_schedule_2026",
            "desk-reservation-2026-form-a",
            "task_test_assignments",
            "部門1//EnglishMaterialsForSpring",
        )
        clean = Cleaner(Pseudonyms(b"k" * 32), (), titles=names)
        for kept in names:
            with self.subTest(kept):
                self.assertEqual((clean.name(kept), clean(kept)), (kept, kept))
        for name, hidden in (
            ("Basic ", "dXNlcjpwYXNz"),
            ("basic ", "YWxhZGRpbjpvcGVuc2VzYW1l"),
            ("Token ", "9944b09199c62bcf9418ad846dd0e4bbdfc6ee4b"),
            ("token ", "550e8400-e29b-41d4-a716-446655440000"),
            ("token ", "Economy-x9Y8z7W6"),
            ("Bearer ", "syntheticvalue"),
            ("鍵 ", "sk-proj-" + "AbCdEfGhIjKlMnOpQrStUv"),
            ("鍵 ", "1//0g" + "AbCdEfGhIjKlMnOpQrStUv"),
        ):
            with self.subTest(hidden):
                for shown in (clean.name(name + hidden), clean(name + hidden)):
                    self.assertNotIn(hidden, shown)
                    self.assertIn("〈秘密〉", shown)

    def test_the_detailed_structure_hides_credentials_and_stays_readable(self):
        class Client(SyntheticClient):
            def fetch_sheet_metadata(self, spreadsheet_id, params):
                data = json.dumps(super().fetch_sheet_metadata(spreadsheet_id, params))
                data = data.replace("=Data!A2*2", f'=IMPORTDATA(\\"https://example.test/?q={RANDOM}\\")')
                return json.loads(data.replace("=Data!A3*2", LONG).replace('"red"', f'"{SECRET}"'))

        cells = [{"sheet": "Data", "cell": "A1", "value": SECRET}]
        args = argparse.Namespace(
            spreadsheet_id=ROOT_ID,
            follow_id=[],
            header=[],
            chunk_rows=None,
            mask_ids=False,
            include_setting_values=False,
        )
        for level in ({}, {"disclosure": "full"}):  # run by a person, and shared on request
            with self.subTest(level), patch.object(structure, "Progress"):
                options = argparse.Namespace(**vars(args), **level)
                document = json.loads(structure.extract(Client(3), options, cells)[0])
                self.assertEqual(document.pop("reviewed_cells"), cells)  # approved one by one
                text = json.dumps(document, ensure_ascii=False)
                self.assertNotIn(SECRET, text)
                self.assertNotIn(RANDOM, text)
                self.assertEqual(document["unfollowed_import_ids"], [CHILD_ID])
                for kept in ("〈秘密〉", LONG, CHILD_ID, ROOT_ID, "Summary", "blue"):
                    self.assertIn(kept, text)

    def test_text_that_looks_like_an_internal_mark_or_overlaps_an_omitted_id_is_not_garbled(self):
        value = f"id={BOOK} mark=\ue0000\ue001 token={SECRET}"
        self.assertEqual(self.clean(value), f"id={BOOK} mark=\ue0000\ue001 〈秘密〉")
        clean = Cleaner(Pseudonyms(b"k" * 32), (), {"", "ID_12345", "ID_12345_LONGER"})
        self.assertEqual(clean("a ID_12345_LONGER b"), "a 〈除いた対象のID〉 b")

    def test_a_sheet_proposal_cannot_write_a_hidden_value_back(self):
        def plan(*changes):
            return plan_from_obj(
                {
                    "spreadsheet_id": BOOK,
                    "purpose": "合成",
                    "tabs": {"data": 0, "〈秘密〉": 1},
                    "changes": list(changes),
                }
            )

        names = Pseudonyms(b"k" * 32)
        for value in (
            "〈秘密〉",
            "〈仮名1〉",
            f"〈{names.cell_value('g', 'string', '値')}〉",
            names.sheet(BOOK, "不明なタブ"),
            f"={names.spreadsheet(BOOK)}",
            {"formula": '=IMPORTDATA("https://example.test/?key=〈秘密〉")'},
            {"formula": '=IF(A1,"〈数式を非開示〉","")'},
            {"formula": "=sheet_ref!A1"},
        ):
            with self.subTest(value), self.assertRaisesRegex(ReviewError, "目印"):
                plan({"op": "write", "sheet": "data", "range": "A1", "values": [[value]]})
        for change in (
            {"op": "rename", "sheet": "data", "title": "〈伏せ字〉"},
            {"op": "note", "sheet": "data", "range": "A1", "text": "〈文字列_0a1b2c3d〉"},
        ):
            with self.subTest(change), self.assertRaisesRegex(ReviewError, "目印"):
                plan(change)
        # What only points at something that exists, and ordinary text in brackets, may stay.
        for change in (
            {"op": "delete", "sheet": "〈秘密〉"},
            {"op": "rename", "sheet": "〈秘密〉", "title": "台帳"},
            {
                "op": "write",
                "sheet": "data",
                "range": "A1",
                "values": [["〈注〉シート1と表1"]],
                "group": "〈伏せ字〉の確認",
            },
        ):
            with self.subTest(change):
                plan(change)


if __name__ == "__main__":
    unittest.main()
