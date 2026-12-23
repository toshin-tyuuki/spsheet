import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import as_person  # noqa: F401
from spsheet_core import projects
from spsheet_get import review_cells_logic, structure
from spsheet_get.cell_args import build_parser, suggestion_from_args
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
        self.assertEqual({p.name for p in self.root.iterdir()}, {"PROJECT.md", "notes", "data", "reviewed", "changes"})
        index = self.root / "PROJECT.md"
        self.assertIn("未調査", index.read_text(encoding="utf-8"))
        index.write_text("keep")
        self.assertEqual(run_cli("project", "init", self.name)[0], 2)
        for _ in range(2):
            self.assertEqual(run_cli("project", "note", self.name)[0], 0)
        self.assertEqual(len(list((self.root / "notes").glob("*.md"))), 2)
        self.assertEqual(index.read_text(), "keep")

    def test_new_file_is_published_only_after_staging_and_never_replaced(self):
        folder = self.root / "data"
        target = folder / "result.json"
        data = b'{"ok":true}'
        with patch.object(projects.os, "fsync", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(OSError):
                projects.write_new(target, data)
        self.assertEqual(list(folder.iterdir()), [])

        def concurrent_writer(_fd):
            self.assertFalse(target.exists())
            target.write_bytes(b"other writer")

        with patch.object(projects.os, "fsync", side_effect=concurrent_writer):
            with self.assertRaises(FileExistsError):
                projects.write_new(target, data)
        self.assertEqual(target.read_bytes(), b"other writer")
        self.assertEqual(list(folder.iterdir()), [target])

    def test_interrupted_creation_leaves_the_name_free_and_never_replaces(self):
        for error in (OSError("synthetic write failure"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with patch.object(projects.os, "fsync", side_effect=error), self.assertRaises(type(error)):
                    projects.project("new", create=True)
                self.assertEqual([p.name for p in Path("projects").iterdir()], [self.name])
        projects.project("new", create=True)
        Path("projects/empty").mkdir()
        for existing in ("new", "empty"):
            with self.subTest(existing=existing), self.assertRaises(FileExistsError):
                projects.project(existing, create=True)
        self.assertEqual(list(Path("projects/empty").iterdir()), [])

    def test_interrupted_note_is_not_left_half_written(self):
        with patch.object(projects.os, "fsync", side_effect=OSError("synthetic write failure")):
            self.assertEqual(run_cli("project", "note", self.name)[0], 2)
        self.assertEqual(list((self.root / "notes").iterdir()), [])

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
        self.assertEqual(set(out.splitlines()), {"案件名\t最終調査日", f"{self.name}\t未調査", f"{name}\t2026-12-14"})
        index.write_text("最終調査日　2026-02-30", encoding="utf-8")
        self.assertIn(f"{name}\t不明", run_cli("project", "list")[1])
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            self.assertIn("まだありません", run_cli("project", "list")[1])
            self.assertFalse(Path("projects").exists())

    def test_project_on_manual_preview_and_delivery(self):
        folder = self.root / "changes"
        proposal = plan(ADD)
        proposal.save(folder / "draft.json")
        with patch.object(cli, "send", return_value=1) as send, redirect_stdout(io.StringIO()):
            self.assertEqual(
                cli.main(
                    [
                        "plan",
                        "--project",
                        self.name,
                        "--changes",
                        "draft.json",
                        "-o",
                        "変更 (1).json",
                        "--send-for-review",
                    ]
                ),
                1,
            )
        saved = folder / "変更 (1).json"
        with patch.object(cli, "review") as review:
            cli.main(["review", str(saved.absolute())])
            review.assert_called_once_with(proposal, None, project=self.name)
        send.assert_called_once_with(
            proposal,
            require_review=True,
            project=self.name,
            path=Path("projects", self.name, "changes", "変更 (1).json"),
        )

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

    def test_project_creation_respects_linux_filename_bytes(self):
        with (
            patch.object(projects.sys, "platform", "linux"),
            patch.object(projects.os, "pathconf", create=True, return_value=12),
        ):
            projects.project("あ" * 4, create=True)
            with self.assertRaisesRegex(ValueError, "12バイト"):
                projects.project("あ" * 5, create=True)

    def test_name_limit_and_no_project_label_inside_draft(self):
        from spsheet_write.changes import parse_plan, show

        name = "A" * 100
        self.assertEqual(projects.project_name(name), name)
        self.assertEqual(run_cli("project", "init", name + "B")[0], 2)
        self.assertEqual(projects.json_path(self.root, "changes", name + ".json").name, name + ".json")
        for invalid in [name + "B", "../bad", None]:
            with self.assertRaises(ValueError):
                parse_plan(show({"project": invalid, "plan": vars(plan(ADD))}).encode())

    def test_oversized_draft_is_rejected_before_execution(self):
        folder = self.root / "changes"
        plan(ADD).save(folder / "draft.json")
        with (
            patch("spsheet_write.changes.LIMIT", 8),
            patch.object(cli, "send") as send,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            cli.main(["plan", "--project", self.name, "--changes", "draft.json", "-o", "saved.json", "--send"])
        send.assert_not_called()
        self.assertFalse((folder / "saved.json").exists())

    def test_structure_in_independent_projects(self):
        run_cli("project", "init", "other")
        with patch.object(structure.google, "reader") as auth:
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
            for args in [
                ("-o", "source.json"),
                ("-o", "../file.json"),
                ("--reviewed-cells", "../../other/reviewed/file.json"),
            ]:
                self.assertEqual(run_cli("structure", SID, "--project", self.name, *args)[0], 2)
            self.assertEqual(run_cli("structure", SID, "--project", "missing")[0], 2)
            auth.assert_not_called()

    def test_read_request_arguments_are_validated_locally(self):
        from spsheet_get import execution

        sid, args = execution.read_request("structure", ["--project", self.name, SID])
        self.assertEqual((sid, args.output.parent), (SID, self.root / "data"))
        header = ["--project", self.name, "--id", SID, "--suggest", "'明細'!A1:D1"]
        self.assertEqual(execution.read_request("header", header)[1].ranges[0].last_col, 4)
        for kind, argv in [
            ("structure", [SID]),
            ("structure", ["--project", self.name, SID, "--chunk-rows", "0"]),
            ("structure", ["--project", self.name, SID, "--chunk-rows", "-1"]),
            ("structure", ["--project", self.name, SID, "--header", "'明細'!A1:B1"]),
            ("structure", ["--project", self.name, SID, "--follow-id", SID]),
            ("structure", ["--project", self.name, SID, "-o", "x.json"]),
            ("structure", ["--project", self.name, "short"]),
            ("structure", ["--project", "missing", SID]),
            ("structure", ["--project", self.name, SID, "--reviewed-cells", "../x.json"]),
            ("header", ["--project", self.name, "--id", SID, "--suggest", "'明細'!A1:D2"]),
            ("cells", ["--project", self.name, "--id", SID]),
            ("cells", ["--id", SID, "--suggest", "'明細'!A1:B2"]),
            ("cells", "--id x"),
        ]:
            with self.subTest(kind=kind, argv=argv), self.assertRaises(execution.Rejected):
                execution.read_request(kind, argv)

    def test_request_executes_with_local_store_and_never_uses_receiver(self):
        from spsheet_core import access
        from spsheet_get import execution

        store = access.Store(":memory:")
        self.addCleanup(store.db.close)
        store.update(SID, {"structure": ("許可", 0)})
        with (
            patch.object(access, "home", return_value=self.root / "home"),
            patch.object(access, "run", side_effect=lambda callback: callback(store)),
            patch.object(
                execution, "fetch_structure", return_value={"ok": True, "status": "構造を保存しました"}
            ) as fetch,
        ):
            code, out, err = run_cli("request", "structure", SID, "--project", self.name)
        self.assertEqual((code, out.strip()), (0, "構造を保存しました"), err)
        fetch.assert_called_once()
        self.assertEqual(store.history()[0][2:], ("取得", "構造と数式の取得"))
        with patch.object(access, "run") as run:
            code, _out, err = run_cli("request", "structure", SID, "--project", self.name, "--wait", "9")
        self.assertEqual(code, 2)
        self.assertIn("--wait", err)
        run.assert_not_called()

    def test_review_destination_and_merged_output(self):
        parser = build_parser()
        args = parser.parse_args(["--project", self.name, "--save-as", "selected.json"])
        suggestion = suggestion_from_args(parser, args)
        self.assertEqual(suggestion.save_as, self.root / "reviewed/selected.json")
        self.assertEqual(
            review_cells_logic.merged_path(suggestion.save_as.absolute()),
            self.root.absolute() / "data/structure-selected.json",
        )

    def test_offline_plan_accepts_only_local_names(self):
        draft = self.root / "changes/draft.json"
        draft.write_text(json.dumps(vars(plan(ADD))))
        with (
            patch("spsheet_core.google.writer") as auth,
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            args = ["plan", "--project", self.name, "--changes", "draft.json", "-o", "proposal.json"]
            self.assertEqual(cli.main(args), 0)
            self.assertTrue(draft.with_name("proposal.json").is_file())
            for option in ["--changes", "-o"]:
                invalid = args.copy()
                invalid[invalid.index(option) + 1] = "../escape.json"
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

    def test_read_project_id_never_creates_and_rejects_bad_markers(self):
        marker = self.root / projects.PROJECT_ID_FILE
        with self.assertRaises(FileNotFoundError):
            projects.read_project_id(self.root)
        with self.assertRaises(ValueError):
            projects.project_id(self.root, create=False)
        self.assertFalse(marker.exists())

        marker.write_text("bad-format", encoding="ascii")
        with self.assertRaises(ValueError):
            projects.read_project_id(self.root)
        self.assertEqual(marker.read_text(encoding="ascii"), "bad-format")

        identity = "project-" + "ab" * 16
        marker.write_text(identity + "\n", encoding="ascii")
        self.assertEqual(projects.read_project_id(self.root), identity)
        self.assertEqual(projects.project_id(self.root, create=False), identity)

        alias = self.root / "linked-id"
        try:
            alias.hardlink_to(marker)
        except OSError:
            pass
        else:
            with self.assertRaises(ValueError):
                projects.read_project_id(self.root)
            alias.unlink()

        target = self.root / "elsewhere"
        target.write_text(identity + "\n", encoding="ascii")
        marker.unlink()
        try:
            marker.symlink_to(target)
        except OSError:
            pass
        else:
            with self.assertRaises(ValueError):
                projects.read_project_id(self.root)

    def test_project_id_creation_is_synced_and_exclusive(self):
        marker = self.root / projects.PROJECT_ID_FILE
        self.assertFalse(marker.exists())
        with patch.object(projects.os, "fsync", wraps=projects.os.fsync) as fsync:
            identity = projects.project_id(self.root)
        self.assertTrue(fsync.called)
        self.assertEqual(marker.read_text(encoding="ascii"), identity + "\n")
        self.assertEqual(projects.project_id(self.root), identity)
        # An empty or malformed marker is refused, never silently recreated.
        for bad in ("", "bad-format"):
            marker.write_text(bad, encoding="ascii")
            with self.assertRaises(ValueError):
                projects.project_id(self.root)
            self.assertEqual(marker.read_text(encoding="ascii"), bad)
