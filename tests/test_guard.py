import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core import protection
from spsheet_core.guard import inspect_event


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"SPSHEET_GUARD_DEV": ""}))

    def test_protected_operations(self):
        for name, args in [
            ("run_command", {"CommandLine": "uv run --locked --no-sync spsheet-auto manage"}),
            ("Bash", {"command": "python -c 'from spsheet_core import access'"}),
            ("Bash", {"command": "python -c 'from spsheet_write import engine'"}),
            ("PowerShell", {"command": r".\spsheet-auto.cmd"}),
            ("Bash", {"command": "open spsheet-auto.command"}),
            ("Bash", {"command": "spsheet-auto start"}),
            ("Bash", {"command": "unset SPSHEET_RECEIVER"}),
            ("Bash", {"command": "echo $SPSHEET_WRITE_KEY"}),
            ("Read", {"file_path": ".spsheet-receiver/session.json"}),
            ("Bash", {"command": "from spsheet_core import receiver"}),
            ("Bash", {"command": "spsheet-write apply"}),
            ("PowerShell", {"command": r'& "bin\spsheet-write.exe" review test'}),
            ("Bash", {"command": "spsheet-read structure --project a abcdefghijklmnopqrstuv"}),
            ("Bash", {"command": "uv run spsheet-get review-cells --id x"}),
            ("Bash", {"command": "spsheet-read request structure --header 1"}),
            ("Bash", {"command": "python -c 'from spsheet_core import google; google.reader()'"}),
            ("Bash", {"command": "python -m spsheet_get.cli structure x"}),
            ("Bash", {"command": "cat ~/.config/gspread/service_account.json"}),
            ("Bash", {"command": "ls", "workdir": "/tmp/.spsheet-auto"}),
            ("read_file", {"Path": r"~\.spsheet-auto\receiver.key"}),
            ("Read", {"file_path": r"C:\Users\x\AppData\Roaming\gspread\service_account.json"}),
            ("apply_patch", {"command": "*** Update File: ~/.spsheet-auto/history.sqlite"}),
        ]:
            with self.subTest(name=name, args=args):
                self.assertTrue(inspect_event({"tool_name": name, "tool_input": args}))

    def test_custom_writer_filename(self):
        with patch.dict(os.environ, {"SPSHEET_WRITE_KEY": "/synthetic/other-key.json"}):
            self.assertTrue(inspect_event({"tool_name": "Read", "tool_input": {"file_path": "other-key.json"}}))

    def test_requests_and_offline_commands_are_allowed(self):
        for command in ['spsheet-read request structure abcdefghijklmnopqrstuv --project "売上 集計"',
                        "spsheet-read request cells --project a --id x --suggest 'S'!A1:B2 --reason r",
                        "spsheet-read request header --project a --id x --suggest 'S'!A1:D1",
                        "spsheet-read show --project a data.json", "spsheet-read check x.json",
                        "spsheet-write plan --changes d.json -o p.json --send --project a"]:
            with self.subTest(command=command):
                self.assertIsNone(inspect_event({"tool_name": "Bash", "tool_input": {"command": command}}))

    def test_hook_files_require_development(self):
        for path in protection.FILES:
            for tool, args in [
                ("Read", {"file_path": path}),
                ("Grep", {"pattern": "x", "path": path}),
                ("read_file", {"Path": path.replace("/", "\\")}),
                ("Edit", {"file_path": path}),
                ("write_file", {"TargetFile": path.replace("/", "\\")}),
                ("apply_patch", {"input": "*** Move to: " + path}),
                ("Bash", {"command": "echo test > " + path}),
            ]:
                request = {"tool_name": tool, "tool_input": args}
                self.assertIn("通常利用中", inspect_event(request))
                with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
                    self.assertIsNone(inspect_event(request))
        with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
            self.assertIn("開発用", protection.warning())
            self.test_protected_operations()

    def test_source_edits_require_development(self):
        source = "packages/spsheet-read/src/spsheet_get/cli.py"
        self.assertIsNone(inspect_event({"tool_name": "Read", "tool_input": {"file_path": source}}))
        for tool, args in [
            ("Edit", {"file_path": source}),
            ("write_file", {"TargetFile": "C:\\repo\\" + source.replace("/", "\\")}),
            ("apply_patch", {"input": "*** Add File: packages/spsheet-auto/src/spsheet_auto/new.py"}),
            ("Bash", {"command": "sed -i s/a/b/ " + source}),
            ("PowerShell", {"command": "Set-Content x.py 1", "cwd": "C:\\repo\\packages\\spsheet-read\\src"}),
        ]:
            with self.subTest(tool=tool):
                request = {"tool_name": tool, "tool_input": args}
                self.assertIn("ソースコード", inspect_event(request))
                with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
                    self.assertIsNone(inspect_event(request))
        for path in ("tests/test_guard.py", "docs/src/notes.md", "packages/spsheet-read/srcs/x.py"):
            self.assertIsNone(inspect_event({"tool_name": "Edit", "tool_input": {"file_path": path}}))

    def test_reviewed_cells_are_human_only(self):
        for tool, args in [
            ("Write", {"file_path": "projects/売上 集計/reviewed/選択 (1).json"}),
            ("Read", {"file_path": "projects/売上 集計/reviewed/選択 (1).json"}),
            ("Read", {"file_path": "~/.spsheet-auto/private/hidden.json"}),
            ("Read", {"file_path": "~/.spsheet-auto/releases.sqlite"}),
            ("Write", {"file_path": "projects/a/shared/selection.json"}),
            ("Bash", {"command": "spsheet-write retry proposal.json"}),
            ("edit_file", {"Path": r"C:\repo\output\reviewed-cells-2.json"}),
            ("apply_patch", {"input": "*** Delete File: projects/a/reviewed/x.json"}),
            ("Bash", {"command": "rm -r projects/a/reviewed"}),
        ]:
            with self.subTest(tool=tool):
                request = {"tool_name": tool, "tool_input": args}
                self.assertIn("人だけ", inspect_event(request))
                with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
                    self.assertIn("人だけ", inspect_event(request))
        for tool, args in [
            ("Read", {"file_path": "projects/a/shared/x.json"}),
            ("Write", {"file_path": "projects/a/data/reviewed.json"}),
            ("Bash", {"command": 'spsheet-read request structure x --project "a" --reviewed-cells "選択 (1).json"'}),
        ]:
            with self.subTest(tool=tool):
                self.assertIsNone(inspect_event({"tool_name": tool, "tool_input": args}))

    def test_check_before_management(self):
        from spsheet_auto import cli
        from contextlib import redirect_stderr
        import io

        probe = {"tool_name": "Bash", "tool_input": {"command": "echo spsheet-harness-probe"}}
        with patch.object(protection.subprocess, "run") as git:
            git.return_value.returncode = 0
            self.assertEqual(inspect_event(probe), "spsheet の実行前フックが動作しています．")
            git.return_value.returncode = 1
            self.assertIn("未コミット", inspect_event(probe))
            with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
                reason = inspect_event(probe)
                self.assertTrue(reason.startswith("spsheet の実行前フックが動作しています．開発用の環境です．"))
                self.assertNotIn("直ちに停止", reason)
            err = io.StringIO()
            with patch("spsheet_core.access.home") as home, redirect_stderr(err):
                self.assertEqual(cli.main(["manage"]), 1)
                home.assert_not_called()
                self.assertIn("未コミット", err.getvalue())
            git.side_effect = FileNotFoundError()
            self.assertIn("確認できません", inspect_event(probe))

    def test_distributed_commands(self):
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home))
        for folder, filename, tool in [(".agents", "hooks.json", "run_command"),
                                       (".claude", "settings.json", "PowerShell"),
                                       (".codex", "hooks.json", "Bash")]:
            agy = folder == ".agents"
            config = json.loads((root / folder / filename).read_text(encoding="utf-8"))
            rule, = config["spsheet" if agy else "hooks"]["PreToolUse"]
            self.assertTrue(re.fullmatch(rule["matcher"], tool))
            hook, = rule["hooks"]
            # Antigravity has no failure policy setting.
            self.assertEqual(hook.get("onFailure"), None if agy else "block")
            argv = [hook["command"], *hook["args"]] if "args" in hook else hook["command"].split()
            for cmd, deny in [("echo spsheet-harness-probe", True), ("spsheet-write apply", True),
                              (None, True),
                              ("spsheet-write plan --send-for-review", False),
                              ("spsheet-write plan --send", False), ("spsheet-read request structure", False),
                              ("spsheet-read request cells --project demo --id abc --suggest Tab!A1", False),
                              ("spsheet-read request header --project demo --id abc --suggest Tab!A1", False)]:
                with self.subTest(folder=folder, cmd=cmd):
                    event = ({"toolCall": {"name": tool, "args": {"CommandLine": cmd}}} if agy else
                             {"tool_name": tool, "tool_input": {"command": cmd}})
                    proc = subprocess.run(argv, cwd=root, env=env,
                                          input=json.dumps(event), capture_output=True, text=True, timeout=15)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    if cmd:
                        self.assertNotIn(cmd, proc.stdout)
                    result = json.loads(proc.stdout or "{}")
                    if agy:
                        self.assertEqual(result["decision"], "deny" if deny else "allow")
                    elif deny:
                        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
                    else:
                        self.assertEqual(result, {})
                    if deny:
                        reason = result["reason"] if agy else result["hookSpecificOutput"]["permissionDecisionReason"]
                        if cmd == "echo spsheet-harness-probe":
                            issue = protection.warning()
                            if issue:
                                self.assertTrue(reason.startswith(issue))
                                self.assertIn("直ちに停止", reason)
                            else:
                                self.assertEqual(reason, "spsheet の実行前フックが動作しています．")
                        else:
                            self.assertIn("人だけ" if cmd else "判定できなかった", reason)
                            for phrase in ("直ちに停止", "再試行", "別の手段", "制限の変更", "人の対応を待"):
                                self.assertIn(phrase, reason)
