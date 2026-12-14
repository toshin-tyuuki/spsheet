import io
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from spsheet_auto import cli, diagnostics


class FakeWindow:
    def withdraw(self):
        pass

    def update_idletasks(self):
        pass

    def destroy(self):
        pass


class DiagnosticsTest(unittest.TestCase):
    def test_checklists_use_only_runtime_and_git_protection_status(self):
        with patch.object(diagnostics, "ROOT", Path.cwd()), \
                patch.object(diagnostics.protection, "warning", return_value=None):
            rows = diagnostics.checks(python_version=(3, 14), find_spec=lambda _: object(),
                                      tk=type("Tk", (), {"Tk": FakeWindow}))
        self.assertTrue(all(ok for _, ok, _ in rows))
        self.assertEqual([name for name, _, _ in rows], [
            "作業フォルダ", "Python 3.14 以降", "spsheet共通パッケージ",
            "Google Sheets接続ライブラリ", "確認画面", "実行前フックの保護対象",
        ])

    def test_failed_checks_report_next_steps_without_exception_details(self):
        rows = [("確認画面", False, "デスクトップ環境を確認してください．")]
        out, err = io.StringIO(), io.StringIO()
        with patch.object(diagnostics, "checks", return_value=rows), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(diagnostics.main(), 1)
        self.assertIn("確認画面", out.getvalue())
        self.assertIn("デスクトップ環境", out.getvalue())
        self.assertIn("鍵，ユーザー設定", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_auto_cli_routes_diagnostic_commands(self):
        with patch("spsheet_auto.diagnostics.main", return_value=7) as check:
            self.assertEqual(cli.main(["check"]), 7)
        check.assert_called_once_with()
        from spsheet_core import receiver
        with patch.object(receiver, "check_receiver", return_value=0) as check_receiver:
            self.assertEqual(cli.main(["check-receiver"]), 0)
        check_receiver.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
