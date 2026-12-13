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
        settings = self.home / ".spsheet-auto" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps(["/synthetic/inbox", "/synthetic/example-key.json"]))
        self.enterContext(patch.dict(os.environ, {"SPSHEET_WRITE_KEY": "", "SPSHEET_GUARD_DEV": ""}))

    def test_protected_operations(self):
        for name, args in [
            ("run_command", {"CommandLine": "uv run --locked --no-sync spsheet-auto start"}),
            ("Bash", {"command": "spsheet-write apply"}),
            ("PowerShell", {"command": r'& "bin\spsheet-write.exe" review test'}),
            ("Bash", {"command": "spsheet-read structure --header 1"}),
            ("Bash", {"command": "cat example-key.json"}),
            ("Bash", {"command": "ls", "workdir": "/tmp/.spsheet-auto"}),
            ("read_file", {"Path": r"~\.spsheet-auto\history.sqlite"}),
            ("edit_file", {"Path": "~/.spsheet-inbox/task.spsheet"}),
            ("Write", {"file_path": "~/.spsheet-inbox/item"}),
            ("apply_patch", {"command": "*** Update File: ~/.spsheet-auto/settings.json"}),
        ]:
            with self.subTest(name=name, args=args):
                self.assertTrue(inspect_event({"tool_name": name, "tool_input": args}, self.home))

    def test_hook_files_are_readable_but_edits_require_development(self):
        for path in protection.FILES:
            event = {"tool_name": "Read", "tool_input": {"file_path": path}}
            self.assertIsNone(inspect_event(event, self.home))
            for tool, args in [
                ("Edit", {"file_path": path}),
                ("write_file", {"TargetFile": path.replace("/", "\\")}),
                ("apply_patch", {"input": "*** Move to: " + path}),
                ("Bash", {"command": "echo test > " + path}),
            ]:
                request = {"tool_name": tool, "tool_input": args}
                self.assertIn("通常利用中", inspect_event(request, self.home))
                with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
                    self.assertIsNone(inspect_event(request, self.home))
        with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
            self.assertIn("開発用", protection.warning())
            self.test_protected_operations()

    def test_check_before_receiving(self):
        from spsheet_auto import cli
        from contextlib import redirect_stderr
        import io

        probe = {"tool_name": "Bash", "tool_input": {"command": "echo spsheet-harness-probe"}}
        with patch.object(protection.subprocess, "run") as git:
            git.return_value.returncode = 0
            self.assertEqual(inspect_event(probe, self.home), "spsheet の実行前フックが動作しています．")
            git.return_value.returncode = 1
            self.assertIn("未コミット", inspect_event(probe, self.home))
            err = io.StringIO()
            with patch.object(cli, "Store") as store, redirect_stderr(err):
                self.assertEqual(cli.main(["start"]), 1)
                store.assert_not_called()
                self.assertIn("受信は開始していません", err.getvalue())
            git.side_effect = FileNotFoundError()
            self.assertIn("確認できません", inspect_event(probe, self.home))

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
            for cmd, deny in [("echo spsheet-harness-probe", True), ("spsheet-write apply", True),
                              (None, True),
                              ("spsheet-write plan --send-for-review", False),
                              ("spsheet-write plan --send", False), ("spsheet-read structure", False)]:
                with self.subTest(folder=folder, cmd=cmd):
                    event = ({"toolCall": {"name": tool, "args": {"CommandLine": cmd}}} if agy else
                             {"tool_name": tool, "tool_input": {"command": cmd}})
                    proc = subprocess.run(rule["hooks"][0]["command"].split(), cwd=root, env=env,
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
