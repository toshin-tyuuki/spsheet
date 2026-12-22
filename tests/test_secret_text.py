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

    def test_a_sheet_proposal_cannot_write_a_hidden_value_back(self):
        for value in (
            "〈秘密〉",
            {"formula": '=IMPORTDATA("https://example.test/?key=〈秘密〉")'},
            {"formula": '="〈伏せ字〉"'},
        ):
            change = {"op": "write", "tab": "data", "range": "A1", "values": [[value]]}
            with self.subTest(value), self.assertRaisesRegex(ReviewError, "目印"):
                plan_from_obj({"spreadsheet_id": BOOK, "purpose": "合成", "tabs": {}, "changes": [change]})


if __name__ == "__main__":
    unittest.main()
