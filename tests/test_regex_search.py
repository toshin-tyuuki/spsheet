import subprocess
import unittest
from unittest.mock import patch

from spsheet_get.regex_search import match_indices


class RegexSearchTest(unittest.TestCase):
    def test_match_positions_and_unicode(self):
        self.assertEqual(match_indices(r"^売上[0-9]+$", ["売上1", "営業売上2", "売上3", "調整"]), [0, 2])

    def test_invalid_pattern(self):
        with self.assertRaisesRegex(ValueError, "照合できません"):
            match_indices("(", ["unknown"])

    def test_timeout_does_not_return_partial_matches(self):
        with patch(
            "spsheet_get.regex_search.subprocess.run", side_effect=subprocess.TimeoutExpired("worker", 5, output=b"[0]")
        ):
            with self.assertRaisesRegex(ValueError, "中止しました"):
                match_indices("a", ["a", "b"])
