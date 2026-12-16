import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from spsheet_auto import cli, diagnostics


class DiagnosticsTest(unittest.TestCase):
    def test_checklists_use_only_runtime_and_git_protection_status(self):
        tk = Mock()
        with patch.object(diagnostics.protection, "warning", return_value=None):
            rows = diagnostics.checks(python_version=(3, 14), find_spec=lambda _: object(), tk=tk)
        self.assertTrue(all(ok for _, ok, _ in rows))
        tk.Tk.return_value.destroy.assert_called_once()
        self.assertCountEqual([name for name, _, _ in rows], [
            "作業フォルダ", "Python 3.14 以降", "spsheet共通パッケージ",
            "Google Sheets接続ライブラリ", "確認画面", "実行前フックの保護対象",
        ])

    def test_failed_checks_report_next_steps_without_exception_details(self):
        with (patch("tkinter.Tk", side_effect=RuntimeError("private-canary")),
              patch.object(diagnostics.protection, "warning", return_value=None),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            self.assertEqual(cli.main(["check"]), 1)
        for hint in ("確認画面", "Tk", "鍵", "実シート"):
            self.assertIn(hint, out.getvalue())
        self.assertNotIn("private-canary", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_auto_cli_routes_diagnostic_commands(self):
        from spsheet_core import receiver
        with patch.object(receiver, "check_receiver", return_value=0) as check_receiver:
            self.assertEqual(cli.main(["check-receiver"]), 0)
        check_receiver.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
