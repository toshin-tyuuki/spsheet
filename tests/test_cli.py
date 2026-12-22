import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import as_person  # noqa: F401
from spsheet_get import cli
from spsheet_get import structure as s
from test_structure import FakeHTTP

SID = "abcdefghijklmnopqrstuv"


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as exc:  # argparse errors
            code = exc.code
    return code, out.getvalue(), err.getvalue()


class DispatchTest(unittest.TestCase):
    def test_request_kind_help_stops_before_validation_or_submission(self):
        from spsheet_get import execution

        with mock.patch.object(execution, "read_request", side_effect=AssertionError):
            for kind in execution.KINDS:
                for flag in ("-h", "--help"):
                    with self.subTest(kind=kind, flag=flag):
                        code, out, err = run_cli("request", kind, flag)
                        self.assertEqual((code, err), (0, ""))
                        self.assertIn(f"spsheet-get request {kind}", out)
                        self.assertIn("--project", out)

    def test_read_help_uses_invoked_name(self):
        for entry, name in ((cli.read_main, "spsheet-read"), (cli.main, "spsheet-get")):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(entry(["--help"]), 0)
            self.assertIn(f"{name} <コマンド>", out.getvalue())

    def test_help_is_argparse_help_and_colored_like_the_other_commands(self):
        env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "PYTHON_COLORS")}
        env["FORCE_COLOR"] = "1"
        with mock.patch.dict(os.environ, env, clear=True):
            for argv in (("--help",), ("request", "--help")):
                with self.subTest(argv=argv):
                    code, out, _ = run_cli(*argv)
                    self.assertEqual(code, 0)
                    self.assertIn("\x1b[", out)
        code, out, _ = run_cli("request", "--help")
        self.assertTrue(out.startswith("usage: spsheet-get request <種類>"))
        for kind in ("structure", "header", "cells", "--reviewed-cells"):
            self.assertIn(kind, out)

    def test_no_command_and_unknown_command_show_usage_with_exit_code_2(self):
        for argv in ((), ("nothing",)):
            with self.subTest(argv=argv):
                code, out, err = run_cli(*argv)
                self.assertEqual((code, out), (2, ""))
                self.assertIn("review-output", err)

    def test_help_lists_every_command(self):
        code, out, _ = run_cli("--help")
        self.assertEqual(code, 0)
        for name in ("structure", "review-cells", "review-output", "show", "check", "dependencies"):
            self.assertIn(name, out)

    def test_every_command_starts_and_prints_its_own_help(self):
        for name in ("structure", "review-cells", "review-output", "show", "check", "dependencies"):
            with self.subTest(command=name):
                code, out, err = run_cli(name, "--help")
                self.assertEqual((code, err), (0, ""))
                self.assertIn("usage:", out)

    def test_review_output_is_reachable_through_the_entry_point(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "structure.json"
            path.write_text(json.dumps({"format_version": 2, "spreadsheets": []}), encoding="utf-8")
            code, out, _ = run_cli("review-output", str(path))
        self.assertEqual(code, 0)
        self.assertIn("見つからなかった", out)


class OutputOptionTest(unittest.TestCase):
    def run_structure(self, *extra):
        client = type("Client", (), {"http_client": FakeHTTP()})()
        with mock.patch.object(s.google, "reader", return_value=client):
            return run_cli("structure", SID, *extra)

    def test_output_creates_parent_folders_and_writes_utf8_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "structure.json"
            code, out, err = self.run_structure("-o", str(path))
            document = json.loads(path.read_bytes().decode("utf-8"))
        self.assertEqual((code, out), (0, ""))
        self.assertEqual(document["spreadsheets"][0]["title"], "対象")
        self.assertIn("structure.json", err)

    def test_progress_is_two_short_lines_when_not_at_a_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            code, out, err = self.run_structure("-o", str(Path(directory) / "structure.json"))
        lines = [line for line in err.splitlines() if line.startswith(("取得開始", "完了"))]
        self.assertEqual((code, out, len(lines)), (0, "", 2))
        self.assertNotIn("\r", err)

    def test_existing_output_file_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "structure.json"
            path.write_text("keep", encoding="utf-8")
            code, _, err = self.run_structure("--output", str(path))
            self.assertEqual(path.read_text(encoding="utf-8"), "keep")
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)

    def test_an_interrupted_save_leaves_the_name_free(self):
        for step in ("write_synced", "publish_staged"):
            with self.subTest(step), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "structure.json"
                with mock.patch.object(s.projects, step, side_effect=OSError("disk full")):
                    code, _, err = self.run_structure("-o", str(path))
                self.assertEqual((code, list(Path(directory).iterdir())), (2, []))
                self.assertIn("cannot save the output", err)
                self.assertEqual(self.run_structure("-o", str(path))[0], 0)

    def test_unusable_output_folder_fails_before_any_api_call(self):
        with tempfile.TemporaryDirectory() as directory:
            blocker = Path(directory) / "output"
            blocker.write_text("not a folder", encoding="utf-8")
            http = FakeHTTP()
            client = type("Client", (), {"http_client": http})()
            with mock.patch.object(s.google, "reader", return_value=client):
                code, _, err = run_cli("structure", SID, "-o", str(blocker / "x.json"))
        self.assertEqual((code, http.calls), (2, []))
        self.assertIn("cannot create the output folder", err)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_warns_only_when_git_does_not_ignore_the_output(self):
        with tempfile.TemporaryDirectory() as directory:
            subprocess.run(["git", "init", "-q", directory], check=True)
            (Path(directory) / ".gitignore").write_text("kept/\n", encoding="utf-8")
            _, _, plain = self.run_structure("-o", str(Path(directory) / "out.json"))
            _, _, ignored = self.run_structure("-o", str(Path(directory) / "kept" / "out.json"))
        self.assertIn("Gitの除外対象ではありません", plain)
        self.assertNotIn("Warning", ignored)

    def test_failed_extraction_leaves_no_file_and_exits_with_1(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "structure.json"
            with mock.patch.object(s.google, "reader", side_effect=RuntimeError("boom")):
                code, _, err = run_cli("structure", SID, "-o", str(path))
            self.assertFalse(path.exists())
        self.assertEqual(code, 1)
        self.assertIn("Extraction failed", err)
        self.assertNotIn("RuntimeError", err)
        self.assertIn("管理者", err)
        self.assertNotIn("boom", err)


if __name__ == "__main__":
    unittest.main()
