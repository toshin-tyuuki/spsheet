import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from spsheet_core import projects
from spsheet_get import review_cells, structure
from spsheet_write import cli
from test_changes import ADD, plan
from test_cli import SID, run_cli
from test_structure import FakeHTTP


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.name = "月別 集計"
        self.root = Path("projects") / self.name
        self.assertEqual(run_cli("project", "init", self.name)[0], 0)

    def test_init_and_notes_preserve_existing_work(self):
        self.assertEqual({p.name for p in self.root.iterdir()},
                         {"PROJECT.md", "notes", "data", "reviewed", "changes"})
        index = self.root / "PROJECT.md"
        self.assertIn("未調査", index.read_text(encoding="utf-8"))
        index.write_text("keep")
        self.assertEqual(run_cli("project", "init", self.name)[0], 2)
        for _ in range(2):
            self.assertEqual(run_cli("project", "note", self.name)[0], 0)
        self.assertEqual(len(list((self.root / "notes").glob("*.md"))), 2)
        self.assertEqual(index.read_text(), "keep")

    def test_names_and_missing_projects(self):
        for name in ["../outside", ".", "NUL", "a:b", "x/y", r"x\y", "a.", ""]:
            with self.subTest(name=name):
                self.assertEqual(run_cli("project", "init", name)[0], 2)
        self.assertEqual(run_cli("project", "note", "other")[0], 2)
        self.assertFalse(Path("projects/other").exists())

    def test_list_only_displays_names_and_valid_footer_dates(self):
        name = "売上・返品（12月）"
        self.assertEqual(run_cli("project", "init", name)[0], 0)
        index = projects.project(name) / "PROJECT.md"
        index.write_text("非公開のメモ\n最終調査日　2026-12-14\n", encoding="utf-8")
        Path("projects/other").mkdir()
        code, out, err = run_cli("project", "list")
        self.assertEqual(code, 0, err)
        self.assertEqual(set(out.splitlines()), {"案件名\t最終調査日", f"{self.name}\t未調査",
                                                f"{name}\t2026-12-14"})
        index.write_text("最終調査日　2026-02-30", encoding="utf-8")
        self.assertIn(f"{name}\t不明", run_cli("project", "list")[1])
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            self.assertIn("まだありません", run_cli("project", "list")[1])
            self.assertFalse(Path("projects").exists())

    def test_project_on_manual_preview_and_delivery(self):
        from spsheet_auto.cli import Inbox

        folder = self.root / "changes"
        proposal = plan(ADD)
        proposal.save(folder / "draft.json")
        inbox = Path("inbox").absolute()
        inbox.mkdir()
        with patch.object(cli, "default_inbox", return_value=inbox), redirect_stdout(io.StringIO()):
            cli.main(["plan", "--project", self.name, "--changes", "draft.json",
                      "-o", "変更 (1).json", "--send-for-review"])
        saved = folder / "変更 (1).json"
        with patch.object(cli, "review") as review:
            cli.main(["review", str(saved.absolute())])
            review.assert_called_once_with(proposal, None, project=self.name)
        received, required, _, name = Inbox(inbox, set()).receive()
        self.assertEqual((received, required, name), (proposal, True, self.name))

    def test_project_label_requires_valid_local_project(self):
        folder = self.root / "changes"
        proposal = plan(ADD)
        proposal.save(folder / "p.json")
        with patch.object(cli, "review") as review:
            cli.main(["review", str(folder / "../changes/p.json")])
            review.assert_called_once_with(proposal, None, project=self.name)
        for name in ["invalid!", "incomplete"]:
            other = Path("projects") / name / "changes"
            other.mkdir(parents=True)
            proposal.save(other / "p.json")
            self.assertIsNone(projects.proposal_project(other / "p.json"))

    def test_footer_and_unreadable_index(self):
        index = self.root / "PROJECT.md"
        index.write_text("最終調査日　2026-12-14\n \t\n　\n", encoding="utf-8-sig")
        self.assertEqual(projects.last_investigation(index), "2026-12-14")
        projects.project("other", create=True)
        read = projects.last_investigation

        def fail_one(path):
            if path == index:
                raise PermissionError()
            return read(path)

        with patch.object(projects, "last_investigation", side_effect=fail_one):
            code, out, err = run_cli("project", "list")
        self.assertEqual(code, 0, err)
        self.assertIn(f"{self.name}\t不明", out)
        self.assertIn("other\t未調査", out)

    def test_name_limit_only_for_projects_and_delivery(self):
        from spsheet_write.changes import ReviewError, parse_plan, show

        name = "A" * 100
        self.assertEqual(projects.project_name(name), name)
        self.assertEqual(run_cli("project", "init", name + "B")[0], 2)
        self.assertEqual(projects.json_path(self.root, "changes", name + ".json").name, name + ".json")
        for invalid in [name + "B", "../bad", None]:
            with self.assertRaises(ReviewError):
                parse_plan(show({"project": invalid, "plan": vars(plan(ADD))}).encode(), delivery=True)

    def test_oversized_delivery_preserves_proposal_and_reports_no_send(self):
        from spsheet_write.changes import show
        folder = self.root / "changes"
        proposal = plan(ADD)
        proposal.save(folder / "draft.json")
        inbox = Path("inbox")
        inbox.mkdir()
        err = io.StringIO()
        with patch.object(cli, "LIMIT", len(show(vars(proposal)).encode())), \
                redirect_stdout(io.StringIO()), redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(["plan", "--project", self.name, "--changes", "draft.json",
                      "-o", "saved.json", "--inbox", str(inbox)])
        self.assertTrue((folder / "saved.json").is_file())
        self.assertEqual(list(inbox.iterdir()), [])
        self.assertIn("送信上限", err.getvalue())
        self.assertIn("送信していません", err.getvalue())

    def test_structure_in_independent_projects(self):
        run_cli("project", "init", "other")
        with patch.object(structure.gspread, "service_account") as auth:
            for name in [self.name, "other"]:
                auth.return_value.http_client = FakeHTTP()
                code, out, err = run_cli("structure", SID, "--project", name, "-o", "source.json")
                self.assertEqual((code, out), (0, ""), err)
                self.assertTrue((Path("projects") / name / "data/source.json").is_file())
            auth.return_value.http_client = FakeHTTP()
            self.assertEqual(run_cli("structure", SID, "--project", self.name)[0], 0)
            self.assertEqual(len(list((self.root / "data").glob("*.json"))), 2)
            self.assertFalse(Path("output").exists())
            auth.reset_mock()
            for args in [("-o", "source.json"), ("-o", "../file.json"),
                         ("--reviewed-cells", "../../other/reviewed/file.json")]:
                self.assertEqual(run_cli("structure", SID, "--project", self.name, *args)[0], 2)
            self.assertEqual(run_cli("structure", SID, "--project", "missing")[0], 2)
            auth.assert_not_called()

    def test_review_destination_and_merged_output(self):
        parser = review_cells.build_parser()
        args = parser.parse_args(["--project", self.name, "--save-as", "selected.json"])
        suggestion = review_cells.suggestion_from_args(parser, args)
        self.assertEqual(suggestion.save_as, self.root / "reviewed/selected.json")
        self.assertEqual(review_cells.merged_path(suggestion.save_as.absolute()),
                         self.root.absolute() / "data/structure-selected.json")

    def test_offline_plan_accepts_only_local_names(self):
        draft = self.root / "changes/draft.json"
        draft.write_text(json.dumps(vars(plan(ADD))))
        with patch.object(cli, "writer") as auth, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            args = ["plan", "--project", self.name, "--changes", "draft.json", "-o", "proposal.json"]
            self.assertEqual(cli.main(args), 0)
            self.assertTrue(draft.with_name("proposal.json").is_file())
            for option in ["--changes", "-o"]:
                invalid = args.copy()
                invalid[invalid.index(option)+1] = "../escape.json"
                with self.assertRaises(SystemExit):
                    cli.main(invalid)
            auth.assert_not_called()
        self.assertFalse((self.root / "escape.json").exists())

    def test_linked_folder_is_rejected(self):
        try:
            (Path("projects") / "linked").symlink_to(self.root.absolute(), target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        with self.assertRaises(ValueError):
            projects.project("linked")
