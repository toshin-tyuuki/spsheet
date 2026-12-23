import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_auto import cli, diagnostics
from spsheet_core import access


class DiagnosticsTest(unittest.TestCase):
    def test_checklists_use_only_runtime_and_git_protection_status(self):
        tk = Mock()
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(diagnostics.protection, "warning", return_value=None),
        ):
            rows = diagnostics.checks(
                python_version=(3, 14),
                find_spec=lambda _: object(),
                tk=tk,
                home=Path(folder),
                env={},
            )
        self.assertTrue(all(ok for _, ok, _ in rows))
        tk.Tk.return_value.destroy.assert_called_once()
        self.assertCountEqual(
            [name for name, _, _ in rows],
            [
                "作業フォルダ",
                "Python 3.14 以降",
                "spsheet共通パッケージ",
                "Google Sheets接続ライブラリ",
                "確認画面",
                "実行前フックの保護対象",
                "実行モード（この端末）：直接実行",
                "分離モード（GAS共有権限）：未設定",
                "履歴DB（未作成）",
            ],
        )

    def test_gui_failure_hints(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(diagnostics.protection, "warning", return_value=None),
        ):
            for error, hint in [(ImportError("private"), "tkinter"), (RuntimeError("private font"), "fontconfig")]:
                tk = Mock()
                tk.Tk.side_effect = error
                rows = diagnostics.checks(tk=tk, home=Path(folder), env={})
                _, ok, detail = next(row for row in rows if row[0] == "確認画面")
                self.assertFalse(ok)
                self.assertIn(hint, detail)
                self.assertNotIn("private", detail)

    def test_failed_checks_report_next_steps_without_exception_details(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch("tkinter.Tk", side_effect=RuntimeError("private-canary")),
            patch.object(diagnostics.protection, "warning", return_value=None),
            patch.object(access, "home", return_value=Path(folder)),
            patch.dict(os.environ, {}, clear=True),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(cli.main(["check"]), 1)
        for hint in ("確認画面", "Tk", "鍵", "実シート", "履歴DB"):
            self.assertIn(hint, out.getvalue())
        self.assertNotIn("private-canary", out.getvalue())
        self.assertEqual(err.getvalue(), "")

    def test_check_history_db_is_read_only_and_reports_version_and_unresolved_count(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            db_path = access.runtime_database(home)
            self.assertEqual(diagnostics.check_history_db(home), ("履歴DB（未作成）", True, ""))

            # Empty SQLite file with version 0 and no tables.
            sqlite3.connect(db_path).close()
            self.assertTrue(diagnostics.check_history_db(home)[1])
            db_path.unlink()

            # Current v7 DB with unresolved and resolved attempts.
            store = access.Store(db_path)
            try:
                store.create_attempt("b", "sheets_write", state="UNKNOWN")
                store.create_attempt("b", "read", state="VISIBLE_UNCONFIRMED")
                store.create_attempt("b", "sheets_write", state="APPLIED")
            finally:
                store.db.close()
            before = db_path.read_bytes()
            label, ok, guidance = diagnostics.check_history_db(home)
            self.assertTrue(ok)
            self.assertIn(f"版 {access.HISTORY_VERSION}", label)
            self.assertIn("未解決 2件", label)
            self.assertEqual(guidance, "")
            self.assertEqual(db_path.read_bytes(), before)

            # Legacy v7 DB (disclosures table present) stays unmodified and points to migration guide.
            legacy_home = home / "legacy"
            legacy_home.mkdir()
            legacy_path = access.runtime_database(legacy_home)
            store = access.Store(legacy_path)
            try:
                with store.db:
                    store.db.execute("CREATE TABLE disclosures (book TEXT)")
            finally:
                store.db.close()
            legacy_bytes = legacy_path.read_bytes()
            legacy_mtime = legacy_path.stat().st_mtime_ns
            label, ok, guidance = diagnostics.check_history_db(legacy_home)
            self.assertFalse(ok)
            self.assertIn("旧形式", label)
            self.assertIn("移行が必要", label)
            self.assertIn("scripts/migrate_history.py", guidance)
            self.assertIn("docs/developer/integration-db.md", guidance)
            self.assertEqual(legacy_path.read_bytes(), legacy_bytes)
            self.assertEqual(legacy_path.stat().st_mtime_ns, legacy_mtime)

            # Older v6 DB stays unmodified and reports version and unresolved count.
            old_home = home / "old"
            old_home.mkdir()
            old_path = access.runtime_database(old_home)
            conn = sqlite3.connect(old_path)
            try:
                conn.execute("CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, state TEXT)")
                conn.execute("INSERT INTO attempts VALUES ('att-1', 'DISPATCHING')")
                conn.execute("INSERT INTO attempts VALUES ('att-2', 'APPLIED')")
                conn.execute("PRAGMA user_version = 6")
                conn.commit()
            finally:
                conn.close()
            old_bytes = old_path.read_bytes()
            label, ok, guidance = diagnostics.check_history_db(old_home)
            self.assertFalse(ok)
            self.assertIn("版 6", label)
            self.assertIn("未解決 1件", label)
            self.assertIn("scripts/migrate_history.py", guidance)
            self.assertEqual(old_path.read_bytes(), old_bytes)

            # Newer DB version does not advise running migration.
            future_home = home / "future"
            future_home.mkdir()
            future_path = access.runtime_database(future_home)
            conn = sqlite3.connect(future_path)
            try:
                conn.execute("CREATE TABLE t (x INTEGER)")
                conn.execute(f"PRAGMA user_version = {access.HISTORY_VERSION + 1}")
                conn.commit()
            finally:
                conn.close()
            label, ok, guidance = diagnostics.check_history_db(future_home)
            self.assertFalse(ok)
            self.assertIn("新しい版", label)
            self.assertNotIn("migrate_history.py", guidance)

            # Hardlink is refused without reading.
            linked_home = home / "linked"
            linked_home.mkdir()
            os.link(db_path, access.runtime_database(linked_home))
            label, ok, _guidance = diagnostics.check_history_db(linked_home)
            self.assertFalse(ok)
            self.assertIn("保存先エラー", label)

    def test_runtime_modes_and_badge_reflect_environment_without_fallback(self):
        direct = diagnostics.runtime_modes({}, hook_issue=None)
        self.assertEqual(direct["receiver"][:2], ("直接実行", True))
        self.assertEqual(direct["separation"][:2], ("未設定", True))
        self.assertEqual(direct["hook"][:2], ("保護対象は一致", True))

        via_receiver = diagnostics.runtime_modes(
            {"SPSHEET_RECEIVER": "1", "SPSHEET_GAS_READER": "EXAMPLE\\ai-reader"},
            hook_issue=None,
        )
        self.assertEqual(via_receiver["receiver"][:2], ("受信プロセス経由", True))
        self.assertIn("check-receiver", via_receiver["receiver"][2])
        self.assertEqual(via_receiver["separation"][:2], ("設定あり", True))
        # Account name itself is not echoed into the summary.
        self.assertNotIn("ai-reader", via_receiver["separation"][2])

        invalid = diagnostics.runtime_modes(
            {"SPSHEET_RECEIVER": "0", "SPSHEET_GAS_READER": "   "},
            hook_issue="開発用の環境です．",
        )
        self.assertFalse(invalid["receiver"][1])
        self.assertIn("直接実行には戻りません", invalid["receiver"][2])
        self.assertFalse(invalid["separation"][1])
        self.assertEqual(invalid["hook"][:2], ("開発用モード", False))

        badge, tip, ok = diagnostics.runtime_mode_badge(
            {"SPSHEET_RECEIVER": "1", "SPSHEET_GAS_READER": "EXAMPLE\\ai-reader"},
            hook_issue=None,
        )
        self.assertTrue(ok)
        self.assertIn("受信プロセス経由", badge)
        self.assertIn("分離：設定あり", badge)
        self.assertIn("docs/user/auto.md", tip)
        self.assertIn("docs/user/agent-installation.md", tip)
        self.assertNotIn("ai-reader", tip)

        warn_badge, _warn_tip, warn_ok = diagnostics.runtime_mode_badge(
            {},
            hook_issue="実行前フックの本体または設定に未コミットの変更があります．",
        )
        self.assertFalse(warn_ok)
        self.assertIn("フック：要確認", warn_badge)

    def test_auto_cli_routes_diagnostic_commands(self):
        from spsheet_core import receiver

        with patch.object(receiver, "check_receiver", return_value=0) as check_receiver:
            self.assertEqual(cli.main(["check-receiver"]), 0)
        check_receiver.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
