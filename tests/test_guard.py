import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core.guard import inspect_event


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        settings = self.home / ".spsheet-auto" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps(["/synthetic/inbox", "/synthetic/example-key.json"]))
        self.enterContext(patch.dict(os.environ, {"SPSHEET_WRITE_KEY": ""}))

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
                            self.assertEqual(reason, "spsheet の実行前フックが動作しています．")
                        else:
                            self.assertIn("人だけ" if cmd else "判定できなかった", reason)
                            for phrase in ("直ちに停止", "再試行", "別の手段", "制限の変更", "人の対応を待"):
                                self.assertIn(phrase, reason)
