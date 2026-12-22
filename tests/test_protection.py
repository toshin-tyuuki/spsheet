"""protection.warning() with synthetic Git answers: no repository state is read."""

import os
import subprocess
import unittest
from unittest.mock import patch

from spsheet_core import protection

SWITCH = protection.GUARD_VARIABLE.upper()


class WarningTest(unittest.TestCase):
    def test_every_git_answer(self):
        def done(code):
            return subprocess.CompletedProcess([], code)

        timeout = subprocess.TimeoutExpired("git", 5)
        # (answers of `git diff`, then `git ls-files`; phrase of the warning, None if clean)
        for case, answers, expected in [
            ("clean", [done(0), done(0)], None),
            ("changed", [done(1)], "未コミットの変更"),
            ("untracked", [done(0), done(1)], "確認できません"),
            ("git failed", [done(128)], "確認できません"),
            ("no git", [FileNotFoundError()], "確認できません"),
            ("diff timed out", [timeout], "確認できません"),
            ("ls-files timed out", [done(0), timeout], "確認できません"),
        ]:
            with (
                self.subTest(case=case),
                patch.dict(os.environ, {SWITCH: ""}),
                patch.object(protection.subprocess, "run", side_effect=answers) as git,
            ):
                result = protection.warning()
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertIn(expected, result)
                self.assertEqual(git.call_count, len(answers))

    def test_development_does_not_ask_git(self):
        with patch.dict(os.environ, {SWITCH: "1"}), patch.object(protection.subprocess, "run") as git:
            self.assertIn("開発用の環境", protection.warning())
        git.assert_not_called()


if __name__ == "__main__":
    unittest.main()
