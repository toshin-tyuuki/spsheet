import hashlib
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

if __package__:
    from .git_support import commit_files, git
else:
    from git_support import commit_files, git
from spsheet_get.cli import read_main

BOOK = "syntheticBook1234567890"
OTHER_BOOK = "anotherBook12345678901"


@unittest.skipUnless(shutil.which("git"), "git がない環境では実行できません")
class DependenciesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Every test starts from the same commit; only a private copy of it is ever changed.
        cls.template = Path(cls.enterClassContext(tempfile.TemporaryDirectory())) / "repo"
        commit_files(
            cls.template,
            {
                "main.py": 'raise RuntimeError("must never execute")\n'
                f'BOOK = "{BOOK}"\n'
                'gc.open_by_key(BOOK).worksheet("シート甲").get("A1:B2")\n'
                'gc.open_by_key(BOOK).worksheet("存在しない表").get_all_values()\n'
                'gc.open_by_key(config["book"])\n'
                'gc.open_by_key(BOOK).worksheet(tab).get("A1")\n',
                "secret_token.py": 'gc.open_by_key("leakedBook123456789012")\n',
                "broken.py": "def broken(:\n",
            },
        )
        cls.commit = git(cls.template, "rev-parse", "HEAD")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = shutil.copytree(self.template, self.root / "repo")
        (self.repo / "untracked.py").write_text('gc.open_by_key("untrackedBook1234567")\n', encoding="utf-8")
        with (self.repo / "main.py").open("a", encoding="utf-8") as out:
            out.write('gc.open_by_key("worktreeOnlyBook123456")\n')

        self.structure = self.root / "structure.json"
        self.structure.write_text(
            json.dumps(
                {
                    "format_version": 2,
                    "disclosure": "full",
                    "extracted_at_utc": "2026-01-01T00:00:00Z",
                    "spreadsheets": [
                        {
                            "spreadsheet_id": BOOK,
                            "title": "合成台帳",
                            "overview": [{"sheet": "シート甲"}, {"sheet": "シート乙"}],
                            "sheets": [
                                {
                                    "name": "シート甲",
                                    "sheet_id": 1,
                                    "rows": 2,
                                    "cols": 2,
                                    "dependencies": [
                                        {"reference": "シート乙", "ranges": ["A1"]},
                                        {
                                            "reference": {
                                                "spreadsheet_id": "importedBook12345678901",
                                                "resolved": True,
                                            },
                                            "ranges": ["B1"],
                                        },
                                        {"reference": {"spreadsheet_id": None, "resolved": False}, "ranges": ["C1"]},
                                    ],
                                    "dynamic_references": ["D1"],
                                    "formula_analysis_issues": [
                                        {"cell": "E1", "resolution": "Ambiguous", "warnings": ["候補が複数あります"]},
                                        {
                                            "cell": "E2",
                                            "resolution": "Unresolved",
                                            "unparsed": True,
                                            "warnings": ["名前が未登録です"],
                                        },
                                    ],
                                    "setting_dependencies": [
                                        {
                                            "location": {"validation_ranges": ["F1"]},
                                            "dependencies": {
                                                "sheets": ["シート乙"],
                                                "imports": [
                                                    {"spreadsheet_id": "settingBook1234567890", "resolved": True}
                                                ],
                                                "dynamic": False,
                                                "unparsed": False,
                                            },
                                        }
                                    ],
                                },
                                {"name": "シート乙", "sheet_id": 2, "rows": 1, "cols": 1},
                            ],
                        }
                    ],
                    "unfollowed_import_ids": ["unfollowedBook1234567"],
                    "failed_imports": [{"spreadsheet_id": "failedBook12345678901"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.gas_dir = self.root / "release"
        self.gas_dir.mkdir()
        body = "function f() {}\n"
        (self.gas_dir / "Code.gs").write_bytes(body.encode("utf-8"))
        self.manifest = self.gas_dir / "manifest.json"
        self.manifest.write_text(
            json.dumps(
                {
                    "format": "spsheet-gas-v1",
                    "binding": "container",
                    "spreadsheet": BOOK,
                    "files": [
                        {"name": "Code.gs", "status": "shared", "sha256": hashlib.sha256(body.encode()).hexdigest()}
                    ],
                    "references": [
                        {
                            "file": "Code.gs",
                            "line": 3,
                            "api": "getSheetByName",
                            "spreadsheet": BOOK,
                            "target": "シート乙",
                            "resolved": True,
                        },
                        {
                            "file": "Code.gs",
                            "line": 5,
                            "api": "getRange",
                            "spreadsheet": None,
                            "target": "〈未解決シート_abc〉",
                            "resolved": False,
                        },
                        {
                            "file": "Code.gs",
                            "line": 7,
                            "api": "openById",
                            "spreadsheet": OTHER_BOOK,
                            "target": None,
                            "resolved": True,
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def run_ledger(self, *extra):
        out = self.root / "ledger.json"
        argv = [
            "dependencies",
            "--python-repo",
            str(self.repo),
            "--structure",
            str(self.structure),
            "--gas-manifest",
            str(self.manifest),
            "--project",
            "合成案件",
            "-o",
            str(out),
            *extra,
        ]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = read_main(argv)
        return code, out

    def run_custom(self, *, structures=(), repos=(), manifests=()):
        self._seq = getattr(self, "_seq", 0) + 1
        out = self.root / f"ledger-{self._seq}.json"
        argv = ["dependencies"]
        for repo in repos:
            argv += ["--python-repo", str(repo)]
        for given in structures:
            argv += ["--structure", str(given)]
        for given in manifests:
            argv += ["--gas-manifest", str(given)]
        argv += ["--project", "合成案件", "-o", str(out)]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = read_main(argv)
        ledger = json.loads(out.read_text(encoding="utf-8")) if code == 0 and out.exists() else None
        return code, ledger, out

    def write_json(self, name, document):
        path = self.root / name
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return path

    def make_repo(self, name, files):
        return commit_files(self.root / name, files)

    def make_gas(self, dirname, files, refs):
        folder = self.root / dirname
        folder.mkdir(parents=True, exist_ok=True)
        entries = []
        for filename, body in files.items():
            data = body.encode("utf-8") if isinstance(body, str) else body
            target = folder / filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            entries.append({"name": filename, "status": "shared", "sha256": hashlib.sha256(data).hexdigest()})
        manifest = folder / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "format": "spsheet-gas-v1",
                    "binding": "container",
                    "spreadsheet": BOOK,
                    "files": entries,
                    "references": refs,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return manifest, folder

    @staticmethod
    def all_strings(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from DependenciesTests.all_strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from DependenciesTests.all_strings(item)

    def test_ledger_integrates_python_structure_and_gas_without_executing(self):
        code, out = self.run_ledger()
        self.assertEqual(code, 0)
        text = out.read_text(encoding="utf-8")
        ledger = json.loads(text)
        self.assertEqual(ledger["format"], "spsheet-dependencies-v1")
        python_source = ledger["sources"][0]
        self.assertEqual(python_source["commit"], self.commit)
        self.assertEqual(python_source["files_scanned"], 1)
        excluded = {item["path"] for item in python_source["excluded_files"]}
        self.assertEqual(excluded, {"secret_token.py", "broken.py"})
        self.assertNotIn("leakedBook123456789012", text)
        self.assertNotIn("untrackedBook1234567", text)
        self.assertNotIn("worktreeOnlyBook123456", text)

        entries = ledger["dependencies"]
        kinds = [entry["kind"] for entry in entries]
        self.assertEqual(kinds.count("python"), 10)
        self.assertEqual(kinds.count("gas"), 3)
        read = [
            entry
            for entry in entries
            if entry["kind"] == "python" and entry["api"] == "get" and entry["sheet"] == "シート甲"
        ]
        self.assertEqual([(entry["spreadsheet"], entry["range"]) for entry in read], [(BOOK, "A1:B2")])
        unresolved_python = [
            entry
            for entry in entries
            if entry["kind"] == "python" and entry["api"] == "open_by_key" and not entry["resolved"]
        ]
        self.assertEqual(len(unresolved_python), 1)
        categories = {
            entry["detail"]["category"] for entry in entries if entry["kind"] == "structure" and "detail" in entry
        }
        self.assertTrue(
            {"reference", "import", "dynamic", "formula-issue", "setting", "setting-import", "unfollowed", "failed"}
            <= categories
        )
        ambiguous = [entry for entry in entries if entry.get("detail", {}).get("resolution") == "Ambiguous"]
        self.assertEqual(
            [(entry["sheet"], entry["range"], entry["resolved"]) for entry in ambiguous], [("シート甲", "E1", False)]
        )
        gas_unresolved = [entry for entry in entries if entry["kind"] == "gas" and not entry["resolved"]]
        self.assertEqual([(entry["target"], entry["line"]) for entry in gas_unresolved], [("〈未解決シート_abc〉", 5)])

    def test_proposals_offer_requests_without_executing_them(self):
        code, out = self.run_ledger()
        self.assertEqual(code, 0)
        proposals = json.loads(out.read_text(encoding="utf-8"))["proposals"]
        commands = [proposal["command"] for proposal in proposals if proposal["command"]]
        for target in (
            "unfollowedBook1234567",
            "importedBook12345678901",
            "settingBook1234567890",
            "failedBook12345678901",
            OTHER_BOOK,
        ):
            self.assertTrue(
                any(target in command and '--project "合成案件"' in command for command in commands), target
            )
        self.assertTrue(any("request structure" in command and "--request-detail" in command for command in commands))
        manual = [proposal for proposal in proposals if proposal["kind"] == "manual-check"]
        self.assertTrue(any(proposal["target"] is None for proposal in manual))
        self.assertTrue(any("複数候補" in proposal["reason"] for proposal in manual))
        self.assertTrue(any("参照するタブが構造の入力にありません" in proposal["reason"] for proposal in manual))
        self.assertTrue(any("タブ名が動的に決まる" in proposal["reason"] for proposal in manual))

    def test_stdout_output_and_input_errors(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = read_main(["dependencies", "--structure", str(self.structure)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["format"], "spsheet-dependencies-v1")

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(read_main(["dependencies", "--python-repo", str(self.root / "missing")]), 2)
        with self.assertRaises(SystemExit) as caught:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                read_main(["dependencies"])
        self.assertEqual(caught.exception.code, 2)
        existing = self.root / "existing.json"
        existing.write_text("{}", encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(read_main(["dependencies", "--structure", str(self.structure), "-o", str(existing)]), 2)
        self.assertEqual(existing.read_text(encoding="utf-8"), "{}")

    def test_output_parent_folder_is_not_created(self):
        # A missing parent folder is an error and is not auto-created, and
        # a failed build leaves nothing behind at the destination.
        missing_parent = self.root / "nope" / "sub"
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = read_main(
                ["dependencies", "--structure", str(self.structure), "-o", str(missing_parent / "out.json")]
            )
        self.assertEqual(code, 2)
        self.assertIn("保存先を作成できませんでした", stderr.getvalue())
        self.assertFalse((self.root / "nope").exists())

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = read_main(
                [
                    "dependencies",
                    "--structure",
                    str(self.root / "missing.json"),
                    "-o",
                    str(self.root / "badparent" / "sub" / "out.json"),
                ]
            )
        self.assertEqual(code, 2)
        self.assertFalse((self.root / "badparent").exists())

        out = self.root / "never-created.json"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = read_main(["dependencies", "--structure", str(self.root / "missing.json"), "-o", str(out)])
        self.assertEqual(code, 2)
        self.assertFalse(out.exists())

    def test_broken_symlink_output_is_refused_before_reading_inputs(self):
        broken = self.root / "broken.json"
        target = self.root / "missing-target.json"
        try:
            broken.symlink_to(target)
        except OSError:
            self.skipTest("symlinks unavailable")
        stderr = io.StringIO()
        with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            code = read_main(["dependencies", "--structure", str(self.root / "missing.json"), "-o", str(broken)])
        self.assertEqual(code, 2)
        self.assertIn("保存先は既存のファイルです", stderr.getvalue())
        self.assertTrue(broken.is_symlink())
        self.assertFalse(target.exists())

    def test_gas_manifest_digest_mismatch_is_rejected(self):
        (self.gas_dir / "Code.gs").write_bytes(b"changed\n")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = read_main(["dependencies", "--gas-manifest", str(self.manifest)])
        self.assertEqual(code, 2)

    def test_setting_resolved_is_not_an_issue_and_dynamic_dict_is_ignored(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "extracted_at_utc": "2026-01-01T00:00:00Z",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "sheets": [
                        {
                            "name": "シート甲",
                            "sheet_id": 1,
                            "dynamic_references": ["D1", {"cell": "Z9", "ranges": ["Z9"]}, 42],
                            "formula_analysis_issues": [
                                {"cell": "E9", "resolution": "Resolved", "unparsed": False, "warnings": []}
                            ],
                            "setting_dependencies": [
                                {
                                    "location": {"validation_ranges": ["F1"]},
                                    "dependencies": {
                                        "sheets": [],
                                        "imports": [],
                                        "dynamic": False,
                                        "unparsed": False,
                                        "resolution": "Resolved",
                                        "parse_status": "parsed",
                                    },
                                },
                                {
                                    "location": {"validation_ranges": ["G1"]},
                                    "dependencies": {
                                        "sheets": [],
                                        "imports": [],
                                        "dynamic": False,
                                        "unparsed": False,
                                        "resolution": "Unresolved",
                                        "parse_status": "parsed",
                                    },
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("setting.json", doc)])
        self.assertEqual(code, 0)
        issues = [e for e in ledger["dependencies"] if e.get("detail", {}).get("category") == "setting-issue"]
        self.assertEqual([e["detail"]["resolution"] for e in issues], ["Unresolved"])
        dynamic = [e["range"] for e in ledger["dependencies"] if e.get("detail", {}).get("category") == "dynamic"]
        self.assertEqual(dynamic, ["D1"])
        self.assertFalse(any(e["range"] == "E9" for e in ledger["dependencies"]))
        self.assertTrue(any("設定内の式の参照" in p["reason"] for p in ledger["proposals"]))

    def test_source_ids_are_unique_no_absolute_paths_and_origin_is_kept(self):
        repo2 = self.make_repo("repo2", {"main.py": f'gc.open_by_key("{OTHER_BOOK}")\n'})
        manifest2, _folder = self.make_gas(
            "release2",
            {"Code.gs": "function g() {}\n"},
            [{"file": "Code.gs", "line": 2, "api": "openById", "spreadsheet": BOOK, "target": None, "resolved": True}],
        )
        code, ledger, _out = self.run_custom(
            repos=[self.repo, repo2], structures=[self.structure], manifests=[self.manifest, manifest2]
        )
        self.assertEqual(code, 0)
        source_ids = [source["source_id"] for source in ledger["sources"]]
        self.assertEqual(len(source_ids), len(set(source_ids)))
        self.assertTrue(all("path" not in source for source in ledger["sources"]))
        self.assertEqual(
            {e["source_id"] for e in ledger["dependencies"] if e["kind"] == "python" and e["file"] == "main.py"},
            {"python-repo:1", "python-repo:2"},
        )
        self.assertEqual(
            {e["source_id"] for e in ledger["dependencies"] if e["kind"] == "gas" and e["file"] == "Code.gs"},
            {"gas-manifest:1", "gas-manifest:2"},
        )
        structure_entries = [e for e in ledger["dependencies"] if e["kind"] == "structure"]
        self.assertTrue(all(e["file"] == e["source_id"] == "structure:1" for e in structure_entries))
        for value in self.all_strings(ledger):
            self.assertNotIn(str(self.root), value)
        reference = next(e for e in structure_entries if e["sheet"] == "シート乙" and e["api"] == "formula")
        self.assertEqual(reference["detail"]["origin_sheet"], "シート甲")
        self.assertEqual(reference["detail"]["origin_spreadsheet"], BOOK)
        self.assertEqual(reference["detail"]["ranges"], ["A1"])
        setting_import = next(e for e in structure_entries if e["detail"]["category"] == "setting-import")
        self.assertEqual(setting_import["detail"]["origin_sheet"], "シート甲")

    def test_duplicate_book_generations_are_rejected(self):
        def doc(sheet_name):
            return {
                "format_version": 2,
                "disclosure": "full",
                "spreadsheets": [{"spreadsheet_id": BOOK, "sheets": [{"name": sheet_name, "sheet_id": 1}]}],
            }

        first = self.write_json("gen1.json", doc("シート甲"))
        second = self.write_json("gen2.json", doc("シート乙"))
        code, ledger, _out = self.run_custom(structures=[first, second])
        self.assertEqual(code, 2)
        self.assertIsNone(ledger)
        both = doc("シート甲")
        both["spreadsheets"].append({"spreadsheet_id": BOOK, "sheets": [{"name": "シート乙", "sheet_id": 2}]})
        code, ledger, _out = self.run_custom(structures=[self.write_json("both.json", both)])
        self.assertEqual(code, 2)
        self.assertIsNone(ledger)

    def test_python_subfolder_rejected_no_fetch_and_deep_syntax_excluded(self):
        sub = self.repo / "sub"
        sub.mkdir(exist_ok=True)
        code, _ledger, _out = self.run_custom(repos=[sub])
        self.assertEqual(code, 2)
        git(self.repo, "remote", "add", "origin", "https://invalid.invalid/repo.git")
        code, ledger, _out = self.run_custom(repos=[self.repo])
        self.assertEqual(code, 0)
        deep = self.make_repo(
            "deeprepo",
            {"deep.py": "x = " + "(" * 5000 + "1" + ")" * 5000 + "\n", "ok.py": f'gc.open_by_key("{BOOK}")\n'},
        )
        code, ledger, _out = self.run_custom(repos=[deep])
        self.assertEqual(code, 0)
        source = ledger["sources"][0]
        self.assertEqual(source["files_scanned"], 1)
        self.assertIn("deep.py", {item["path"] for item in source["excluded_files"]})
        rec = self.make_repo("recrepo", {"a.py": 'gc.open_by_key("x")\n'})
        with patch("spsheet_get.python_refs.analyze", side_effect=RecursionError):
            code, ledger, _out = self.run_custom(repos=[rec])
        self.assertEqual(code, 0)
        excluded = ledger["sources"][0]["excluded_files"]
        self.assertEqual([item["path"] for item in excluded], ["a.py"])
        self.assertIn("深さ", excluded[0]["reason"])

    def test_git_calls_disable_lazy_fetch_and_fail_safely_if_unsupported(self):
        from spsheet_get import dependencies as deps

        real_run = subprocess.run
        calls = []

        def recording_run(argv, **kwargs):
            calls.append(list(argv))
            return real_run(argv, **kwargs)

        with patch.object(deps.subprocess, "run", recording_run):
            code, _ledger, _out = self.run_custom(repos=[self.repo])
        self.assertEqual(code, 0)
        self.assertTrue(calls)
        subcommands = set()
        for argv in calls:
            self.assertEqual(argv[0], "git")
            self.assertIn("--no-lazy-fetch", argv)
            self.assertNotIn("fetch", argv)
            self.assertNotIn("pull", argv)
            # The flag is a global option: before "-C" and the subcommand.
            self.assertEqual(argv[1], "--no-lazy-fetch")
            self.assertLess(argv.index("--no-lazy-fetch"), argv.index("-C"))
            subcommands.add(argv[argv.index("-C") + 2])
        self.assertTrue(subcommands)
        self.assertLessEqual(subcommands, {"rev-parse", "ls-tree", "cat-file"})

        failed_calls = []

        def unsupported_run(argv, **kwargs):
            failed_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 129, stdout=b"", stderr=b"unknown option: --no-lazy-fetch\n")

        with patch.object(deps.subprocess, "run", unsupported_run):
            code, ledger, _out = self.run_custom(repos=[self.repo])
        self.assertEqual(code, 2)
        self.assertIsNone(ledger)
        self.assertEqual(len(failed_calls), 1)
        self.assertIn("--no-lazy-fetch", failed_calls[0])

    def test_credential_filenames_exclude_only_clear_cases(self):
        repo = self.make_repo(
            "credrepo",
            {
                "passwords.py": 'gc.open_by_key("passwordBook123456789")\n',
                "credentials.py": 'gc.open_by_key("credentialBook123456")\n',
                "secret_token.py": 'gc.open_by_key("leakedBook123456789012")\n',
                "api_key.py": 'gc.open_by_key("apiKeyBook1234567890123")\n',
                "tokenloader.py": f'gc.open_by_key("{BOOK}")\n',
                "token_loader.py": f'gc.open_by_key("{BOOK}")\n',
                "main.py": f'gc.open_by_key("{BOOK}")\n',
            },
        )
        code, ledger, _out = self.run_custom(repos=[repo])
        self.assertEqual(code, 0)
        excluded = {item["path"] for item in ledger["sources"][0]["excluded_files"]}
        self.assertTrue({"passwords.py", "credentials.py", "secret_token.py", "api_key.py"} <= excluded)
        scanned_files = {e["file"] for e in ledger["dependencies"]}
        self.assertIn("tokenloader.py", scanned_files)
        self.assertIn("token_loader.py", scanned_files)
        text = json.dumps(ledger, ensure_ascii=False)
        for leaked in (
            "passwordBook123456789",
            "credentialBook123456",
            "leakedBook123456789012",
            "apiKeyBook1234567890123",
        ):
            self.assertNotIn(leaked, text)

    def test_short_id_is_unresolved_and_env_names_are_kept_in_detail(self):
        repo = self.make_repo("shortrepo", {"main.py": 'gc.open_by_key("short123")\ngc.open_by_key(cfg["book"])\n'})
        code, ledger, _out = self.run_custom(repos=[repo], structures=[self.structure])
        self.assertEqual(code, 0)
        short = [e for e in ledger["dependencies"] if e["spreadsheet"] == "short123"]
        self.assertEqual(len(short), 1)
        self.assertFalse(short[0]["resolved"])
        self.assertTrue(short[0]["detail"]["invalid_id"])
        self.assertTrue(any(p["target"] == "short123" and "IDの形式" in p["reason"] for p in ledger["proposals"]))
        fake = [
            {
                "line": 1,
                "column": 1,
                "book": BOOK,
                "book_title": None,
                "tab": None,
                "range": None,
                "operation": "open",
                "method": "open_by_key",
                "resolved": True,
                "env_names": ["SYNTHETIC_BOOK_ENV"],
            }
        ]
        with patch("spsheet_get.python_refs.analyze", return_value=fake):
            code, ledger, _out = self.run_custom(repos=[self.repo], structures=[self.structure])
        self.assertEqual(code, 0)
        entry = ledger["dependencies"][0]
        self.assertEqual(entry["detail"]["env_names"], ["SYNTHETIC_BOOK_ENV"])
        env_repo = self.make_repo(
            "envrepo", {"main.py": 'import os\ngc.open_by_key(os.environ["SYNTHETIC_BOOK_ENV"])\n'}
        )
        code, ledger, _out = self.run_custom(repos=[env_repo])
        self.assertEqual(code, 0)
        entry = ledger["dependencies"][0]
        self.assertIsNone(entry["spreadsheet"])
        self.assertEqual(entry["detail"]["env_names"], ["SYNTHETIC_BOOK_ENV"])
        self.assertTrue(any("SYNTHETIC_BOOK_ENV" in p["reason"] for p in ledger["proposals"]))

    def test_pseudonym_and_sheet_ref_get_proposals_without_guessing(self):
        book_a = "<spreadsheet-aaaa1111>"
        book_b = "<spreadsheet-bbbb2222>"
        doc = {
            "format_version": 2,
            "disclosure": "limited",
            "extracted_at_utc": "2026-01-01T00:00:00Z",
            "spreadsheets": [
                {
                    "spreadsheet_id": book_a,
                    "sheets": [
                        {
                            "name": "シート_aaa",
                            "sheet_id": 0,
                            "dependencies": [
                                {"reference": "シート_bbb", "ranges": ["A1"]},
                                {"reference": "sheet_ref", "ranges": ["B1"]},
                                {"reference": "シート_zzz", "ranges": ["C1"]},
                                {
                                    "reference": {"spreadsheet_id": "<spreadsheet-def456>", "resolved": True},
                                    "ranges": ["D1"],
                                },
                                {"reference": {"spreadsheet_id": None, "resolved": False}, "ranges": ["E1"]},
                            ],
                            "setting_dependencies": [
                                {
                                    "location": {"validation_ranges": ["F1"]},
                                    "dependencies": {
                                        "sheets": ["sheet_ref", "シート_ccc"],
                                        "imports": [{"spreadsheet_id": "<spreadsheet-9999cccc>", "resolved": True}],
                                        "dynamic": False,
                                        "unparsed": False,
                                        "resolution": "Resolved",
                                    },
                                }
                            ],
                        },
                        {"name": "シート_bbb", "sheet_id": 1},
                    ],
                },
                {
                    "spreadsheet_id": book_b,
                    "sheets": [
                        {
                            "name": "シート_111111",
                            "sheet_id": 10,
                            "dependencies": [
                                {"reference": "シート_222222", "ranges": ["A1"]},
                                {"reference": "シート_999999", "ranges": ["B1"]},
                            ],
                        },
                        {"name": "シート_222222", "sheet_id": 11},
                    ],
                },
            ],
            "unfollowed_import_ids": ["<spreadsheet-7777dddd>"],
            "failed_imports": [{"spreadsheet_id": "<spreadsheet-8888eeee>"}],
        }
        code, ledger, _out = self.run_custom(
            structures=[self.write_json("limited.json", doc)], repos=[self.repo], manifests=[self.manifest]
        )
        self.assertEqual(code, 0)
        proposals = ledger["proposals"]
        commands = [p["command"] for p in proposals if p["command"]]
        for command in commands:
            self.assertNotIn(BOOK, command)
            self.assertNotIn(OTHER_BOOK, command)
            self.assertNotIn("<spreadsheet-", command)
        targets = {p["target"] for p in proposals}
        self.assertTrue(
            {"<spreadsheet-def456>", "<spreadsheet-9999cccc>", "<spreadsheet-7777dddd>", "<spreadsheet-8888eeee>"}
            <= targets
        )
        self.assertTrue(any(p["target"] == BOOK and "入力不足" in p["reason"] for p in proposals))
        sheet_ref_entries = [e for e in ledger["dependencies"] if e["sheet"] == "sheet_ref"]
        self.assertTrue(sheet_ref_entries)
        self.assertTrue(all(not e["resolved"] for e in sheet_ref_entries))
        self.assertTrue(any("sheet_ref" in p["reason"] for p in proposals))
        missing = [p for p in proposals if p["reason"].startswith("参照するタブが構造の入力にありません")]
        missing_evidence = " ".join("\\n".join(p["evidence"]) for p in missing)
        self.assertIn("シート_999999", missing_evidence)
        self.assertNotIn("-> シート_222222", missing_evidence)
        self.assertFalse(any(e.get("detail", {}).get("category") == "setting-issue" for e in ledger["dependencies"]))

    def test_gas_target_kinds_missing_drive_and_insert_rules(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "named_ranges": [{"name": "消費税率", "range": "'明細'!B1"}],
                    "sheets": [
                        {"name": "明細", "sheet_id": 0},
                        {"name": "シート甲", "sheet_id": 1},
                        {"name": "シート乙", "sheet_id": 2},
                    ],
                }
            ],
        }
        manifest, _folder = self.make_gas(
            "kinds",
            {"Code.gs": "function f() {}\n"},
            [
                {
                    "file": "Code.gs",
                    "line": 3,
                    "api": "getSheetByName",
                    "spreadsheet": BOOK,
                    "target": "存在しない表",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 5,
                    "api": "getName",
                    "spreadsheet": BOOK,
                    "target": "シート甲",
                    "resolved": True,
                },
                {
                    "file": "Code.gs",
                    "line": 7,
                    "api": "getRange",
                    "spreadsheet": BOOK,
                    "target": "存在しない表",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 9,
                    "api": "getRangeByName",
                    "spreadsheet": BOOK,
                    "target": "存在しない名前",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 11,
                    "api": "getRangeByName",
                    "spreadsheet": BOOK,
                    "target": "消費税率",
                    "resolved": True,
                },
                {
                    "file": "Code.gs",
                    "line": 13,
                    "api": "insertSheet",
                    "spreadsheet": BOOK,
                    "target": "〈未解決シート_new〉",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 15,
                    "api": "getFileById",
                    "spreadsheet": None,
                    "target": None,
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 17,
                    "api": "openById",
                    "spreadsheet": OTHER_BOOK,
                    "target": None,
                    "resolved": True,
                },
                {
                    "file": "Code.gs",
                    "line": 19,
                    "api": "openByUrl",
                    "spreadsheet": None,
                    "target": None,
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 21,
                    "api": "setName",
                    "spreadsheet": BOOK,
                    "target": "変更後の表",
                    "resolved": False,
                },
            ],
        )
        code, ledger, _out = self.run_custom(structures=[self.write_json("kinds.json", doc)], manifests=[manifest])
        self.assertEqual(code, 0)
        gas = {e["line"]: e for e in ledger["dependencies"] if e["kind"] == "gas"}
        self.assertEqual(
            {line: e["detail"]["target_kind"] for line, e in gas.items()},
            {
                3: "sheet",
                5: "sheet",
                7: "range",
                9: "named",
                11: "named",
                13: "sheet",
                15: "file",
                17: "file",
                19: "url",
                21: "sheet",
            },
        )
        self.assertIsNone(gas[9]["sheet"])
        self.assertEqual(gas[9]["target"], "存在しない名前")
        self.assertEqual(gas[7]["sheet"], "存在しない表")
        proposals = ledger["proposals"]
        missing = [p for p in proposals if p["reason"].startswith("参照するタブが構造の入力にありません")]
        missing_evidence = " ".join(" ".join(p["evidence"]) for p in missing)
        self.assertIn("Code.gs:3", missing_evidence)
        self.assertIn("Code.gs:7", missing_evidence)
        self.assertNotIn("Code.gs:9", missing_evidence)
        self.assertNotIn("Code.gs:13", missing_evidence)
        self.assertNotIn("Code.gs:15", missing_evidence)
        self.assertNotIn("Code.gs:21", missing_evidence)
        self.assertTrue(
            any(
                "名前付き範囲が構造の入力にありません" in p["reason"] and "Code.gs:9" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        self.assertFalse(any("Code.gs:11" in " ".join(p["evidence"]) for p in proposals))
        self.assertTrue(
            any("insertSheet" in p["reason"] and "Code.gs:13" in " ".join(p["evidence"]) for p in proposals)
        )
        self.assertTrue(
            any("Driveファイル" in p["reason"] and "Code.gs:15" in " ".join(p["evidence"]) for p in proposals)
        )
        self.assertTrue(any(p["command"] and OTHER_BOOK in p["command"] for p in proposals))

    def test_chart_source_ranges_are_recorded_like_pivot_sources(self):
        doc = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "syntheticbook1234567890",
                    "sheets": [
                        {"name": "明細", "sheet_id": 0},
                        {
                            "name": "図",
                            "sheet_id": 1,
                            "charts": [
                                {
                                    "chart_id": 5,
                                    "sources": ["'明細'!A1:B9", {"sheetId": 9}, "range_ref", "'欠落'!A1:B9"],
                                }
                            ],
                        },
                    ],
                }
            ],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("chart.json", doc)])
        self.assertEqual(code, 0)
        charts = [e for e in ledger["dependencies"] if e.get("detail", {}).get("category") == "chart"]
        self.assertEqual(
            [(e["sheet"], e["range"], e["resolved"]) for e in charts],
            [
                ("明細", "A1:B9", True),
                (None, None, False),
                ("range_ref", None, False),
                ("欠落", "A1:B9", True),
            ],
        )
        self.assertEqual(charts[0]["detail"]["origin_sheet"], "図")
        self.assertEqual(charts[1]["detail"]["grid_range"], {"sheetId": 9})
        self.assertEqual(
            sorted((p["kind"], line) for p in ledger["proposals"] for line in p["evidence"]),
            [("manual-check", f"図 -> {place}") for place in ("?", "range_ref", "欠落!A1:B9")],
        )

    def test_pivot_and_named_range_dependencies_are_recorded(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "named_ranges": [
                        {"name": "消費税率", "range": "'明細'!B1"},
                        {"name": "範囲なし", "range": "sheet_ref!A1"},
                        {
                            "name": "辞書範囲",
                            "range": {
                                "sheetId": 1,
                                "startRowIndex": 1,
                                "endRowIndex": 3,
                                "startColumnIndex": 1,
                                "endColumnIndex": 3,
                            },
                        },
                    ],
                    "sheets": [
                        {"name": "明細", "sheet_id": 0},
                        {
                            "name": "集計",
                            "sheet_id": 1,
                            "pivot_tables": [
                                {
                                    "cell": "B2",
                                    "source": {
                                        "sheetId": 0,
                                        "startRowIndex": 0,
                                        "endRowIndex": 100,
                                        "startColumnIndex": 0,
                                        "endColumnIndex": 5,
                                    },
                                },
                                {"cell": "D2", "unsupported": True},
                            ],
                        },
                    ],
                }
            ],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("pivot.json", doc)])
        self.assertEqual(code, 0)
        pivots = [e for e in ledger["dependencies"] if e.get("detail", {}).get("category") == "pivot"]
        self.assertEqual(len(pivots), 2)
        main_pivot = next(e for e in pivots if e["detail"]["cell"] == "B2")
        self.assertEqual((main_pivot["sheet"], main_pivot["range"], main_pivot["resolved"]), ("明細", "A1:E100", True))
        self.assertEqual(main_pivot["detail"]["origin_sheet"], "集計")
        unsupported = next(e for e in pivots if e["detail"]["cell"] == "D2")
        self.assertFalse(unsupported["resolved"])
        self.assertEqual(unsupported["range"], "D2")
        named = {
            e["detail"]["name"]: e
            for e in ledger["dependencies"]
            if e.get("detail", {}).get("category") == "named-range"
        }
        self.assertEqual(
            (named["消費税率"]["sheet"], named["消費税率"]["range"], named["消費税率"]["resolved"]),
            ("明細", "B1", True),
        )
        self.assertEqual((named["範囲なし"]["sheet"], named["範囲なし"]["resolved"]), ("sheet_ref", False))
        self.assertEqual((named["辞書範囲"]["sheet"], named["辞書範囲"]["range"]), ("集計", "B2:C3"))
        self.assertTrue(any("ピボットテーブルの元範囲" in p["reason"] for p in ledger["proposals"]))
        self.assertTrue(any("名前付き範囲の参照先タブ" in p["reason"] for p in ledger["proposals"]))

    def test_grid_range_shapes_are_not_recorded_as_a_single_cell(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "named_ranges": [
                        {"name": "全体", "range": {"sheetId": 0}},
                        {"name": "開放", "range": {"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 1}},
                        {
                            "name": "空",
                            "range": {
                                "sheetId": 0,
                                "startRowIndex": 1,
                                "endRowIndex": 1,
                                "startColumnIndex": 0,
                                "endColumnIndex": 2,
                            },
                        },
                        {"name": "列全体", "range": {"sheetId": 0, "startColumnIndex": 1, "endColumnIndex": 3}},
                    ],
                    "sheets": [
                        {
                            "name": "明細",
                            "sheet_id": 0,
                            "pivot_tables": [
                                {"cell": "B2", "source": {"sheetId": 0}},
                                {"cell": "D2", "source": {"sheetId": 0, "startRowIndex": 1, "startColumnIndex": 1}},
                                {
                                    "cell": "F2",
                                    "source": {
                                        "sheetId": 0,
                                        "startRowIndex": 2,
                                        "endRowIndex": 2,
                                        "startColumnIndex": 0,
                                        "endColumnIndex": 1,
                                    },
                                },
                            ],
                        },
                        {"name": "集計", "sheet_id": 1},
                    ],
                }
            ],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("gridranges.json", doc)])
        self.assertEqual(code, 0)
        pivots = {
            e["detail"]["cell"]: e for e in ledger["dependencies"] if e.get("detail", {}).get("category") == "pivot"
        }
        # Whole sheet: the tab is identified and no coordinate is invented.
        self.assertEqual((pivots["B2"]["sheet"], pivots["B2"]["range"], pivots["B2"]["resolved"]), ("明細", None, True))
        self.assertNotIn("grid_range", pivots["B2"]["detail"])
        # One-sided open and empty ranges keep the raw GridRange as evidence
        # and are not recorded as resolved point ranges.
        for cell in ("D2", "F2"):
            self.assertEqual(
                (pivots[cell]["sheet"], pivots[cell]["range"], pivots[cell]["resolved"]), ("明細", None, False)
            )
            self.assertIn("grid_range", pivots[cell]["detail"])
        named = {
            e["detail"]["name"]: e
            for e in ledger["dependencies"]
            if e.get("detail", {}).get("category") == "named-range"
        }
        self.assertEqual(
            (named["全体"]["sheet"], named["全体"]["range"], named["全体"]["resolved"]), ("明細", None, True)
        )
        self.assertEqual((named["列全体"]["sheet"], named["列全体"]["range"]), ("明細", "B:C"))
        self.assertEqual((named["開放"]["range"], named["開放"]["resolved"]), (None, False))
        self.assertIn("grid_range", named["開放"]["detail"])
        self.assertEqual((named["空"]["range"], named["空"]["resolved"]), (None, False))
        self.assertIn("grid_range", named["空"]["detail"])

    def test_grid_range_with_unresolved_sheet_id_keeps_raw_range(self):
        # {"sheetId": 9} carries no coordinates, so it reads as a whole
        # sheet; but sheet 9 is not in this book, so the raw GridRange
        # must survive as evidence instead of disappearing behind
        # sheet=None / range=None.
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "named_ranges": [{"name": "未知タブ全体", "range": {"sheetId": 9}}],
                    "sheets": [
                        {"name": "明細", "sheet_id": 0, "pivot_tables": [{"cell": "B2", "source": {"sheetId": 9}}]},
                        {"name": "集計", "sheet_id": 1},
                    ],
                }
            ],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("unresolved-gridrange.json", doc)])
        self.assertEqual(code, 0)
        named = {
            e["detail"]["name"]: e
            for e in ledger["dependencies"]
            if e.get("detail", {}).get("category") == "named-range"
        }
        self.assertEqual(
            (named["未知タブ全体"]["sheet"], named["未知タブ全体"]["range"], named["未知タブ全体"]["resolved"]),
            (None, None, False),
        )
        self.assertEqual(named["未知タブ全体"]["detail"]["grid_range"], {"sheetId": 9})
        pivots = {
            e["detail"]["cell"]: e for e in ledger["dependencies"] if e.get("detail", {}).get("category") == "pivot"
        }
        self.assertEqual((pivots["B2"]["sheet"], pivots["B2"]["range"], pivots["B2"]["resolved"]), (None, None, False))
        self.assertEqual(pivots["B2"]["detail"]["grid_range"], {"sheetId": 9})

    def test_gas_manifest_limits_duplicates_and_parent_links(self):
        code, ledger, _out = self.run_custom(manifests=[self.manifest])
        self.assertEqual(code, 0)
        self.assertTrue(any("manifestに掲載されていない" in limit for limit in ledger["limits"]))
        digest = hashlib.sha256(b"function f() {}\n").hexdigest()
        dup_dir = self.root / "dupgas"
        dup_dir.mkdir()
        (dup_dir / "Code.gs").write_bytes(b"function f() {}\n")
        dup = dup_dir / "manifest.json"
        dup.write_text(
            json.dumps(
                {
                    "format": "spsheet-gas-v1",
                    "files": [{"name": "Code.gs", "sha256": digest}, {"name": "Code.gs", "sha256": digest}],
                    "references": [],
                }
            ),
            encoding="utf-8",
        )
        code, _ledger, _out = self.run_custom(manifests=[dup])
        self.assertEqual(code, 2)
        many = self.write_json(
            "many.json",
            {
                "format": "spsheet-gas-v1",
                "files": [{"name": f"f{i}.gs", "sha256": "a" * 64} for i in range(201)],
                "references": [],
            },
        )
        code, _ledger, _out = self.run_custom(manifests=[many])
        self.assertEqual(code, 2)
        big_manifest, _folder = self.make_gas("biggas", {"Big.gs": b"x" * 1_000_001}, [])
        code, _ledger, _out = self.run_custom(manifests=[big_manifest])
        self.assertEqual(code, 2)
        outside = self.root / "outside"
        outside.mkdir(exist_ok=True)
        (outside / "Code.gs").write_bytes(b"function f() {}\n")
        link_dir = self.root / "linkgas"
        link_dir.mkdir(exist_ok=True)
        try:
            (link_dir / "pathlink").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        link_manifest = link_dir / "manifest.json"
        link_manifest.write_text(
            json.dumps(
                {
                    "format": "spsheet-gas-v1",
                    "files": [{"name": "pathlink/Code.gs", "sha256": digest}],
                    "references": [],
                }
            ),
            encoding="utf-8",
        )
        code, _ledger, _out = self.run_custom(manifests=[link_manifest])
        self.assertEqual(code, 2)

    def test_formula_cell_dynamic_and_unresolved_import_are_not_duplicated(self):
        # Mirrors formula_groups output: a dynamic INDIRECT cell appears in
        # dynamic_references and as a Dynamic issue; an unresolved
        # IMPORTRANGE cell appears in all three lists.
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "sheets": [
                        {
                            "name": "集計",
                            "sheet_id": 1,
                            "dependencies": [
                                {"reference": {"spreadsheet_id": None, "resolved": False}, "ranges": ["C1:C3"]},
                                {"reference": "明細", "ranges": ["A1", "C1"]},
                            ],
                            "dynamic_references": ["B1", "C1", "C2"],
                            "formula_analysis_issues": [
                                {"cell": "B1", "resolution": "Dynamic", "unparsed": False, "warnings": ["INDIRECT"]},
                                {"cell": "C1", "resolution": "Dynamic", "unparsed": False, "warnings": ["IMPORTRANGE"]},
                                {"cell": "C2", "resolution": "Dynamic", "unparsed": False, "warnings": ["IMPORTRANGE"]},
                                {
                                    "cell": "E1",
                                    "resolution": "Unresolved",
                                    "unparsed": True,
                                    "warnings": ["名前が未登録です"],
                                },
                            ],
                        },
                        {"name": "明細", "sheet_id": 2},
                    ],
                }
            ],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("dupcell.json", doc)])
        self.assertEqual(code, 0)
        entries = ledger["dependencies"]
        b1 = [e for e in entries if e.get("range") == "B1"]
        self.assertEqual([e["detail"]["category"] for e in b1], ["dynamic"])
        imports = [e for e in entries if e["detail"]["category"] == "import"]
        self.assertEqual([e["detail"]["ranges"] for e in imports], [["C1:C3"]])
        self.assertTrue(any(e["detail"]["category"] == "reference" and "C1" in e["detail"]["ranges"] for e in entries))
        # C2 lies inside the import interval C1:C3, so it keeps no row of its own.
        self.assertFalse(any(e.get("range") == "C2" for e in entries))
        self.assertTrue(
            any(
                e["range"] == "E1" and e["detail"]["category"] == "formula-issue" and e["detail"]["unparsed"]
                for e in entries
            )
        )
        proposals = ledger["proposals"]
        b1_proposals = [p for p in proposals if "集計!B1" in " ".join(p["evidence"])]
        self.assertEqual(len(b1_proposals), 1)
        self.assertFalse(any("集計!C1" in " ".join(p["evidence"]) for p in proposals))
        self.assertFalse(any("集計!C2" in " ".join(p["evidence"]) for p in proposals))

    def test_gas_manifest_resolved_index_match_is_not_ledger_resolution(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "named_ranges": [{"name": "消費税率", "range": "'明細'!B1"}],
                    "sheets": [{"name": "明細", "sheet_id": 0}],
                }
            ],
        }
        manifest, _folder = self.make_gas(
            "indexmatch",
            {"Code.gs": "function f() {}\n"},
            [
                {
                    "file": "Code.gs",
                    "line": 3,
                    "api": "getSheetByName",
                    "spreadsheet": BOOK,
                    "target": "明細",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 5,
                    "api": "getSheetByName",
                    "spreadsheet": BOOK,
                    "target": "存在しない表",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 7,
                    "api": "getSheetByName",
                    "spreadsheet": BOOK,
                    "target": "〈未解決シート_abc〉",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 9,
                    "api": "getRangeByName",
                    "spreadsheet": BOOK,
                    "target": "消費税率",
                    "resolved": False,
                },
            ],
        )
        code, ledger, _out = self.run_custom(structures=[self.write_json("indexmatch.json", doc)], manifests=[manifest])
        self.assertEqual(code, 0)
        gas = {e["line"]: e for e in ledger["dependencies"] if e["kind"] == "gas"}
        # Statically named targets are identified in the ledger even when the
        # manifest claim (which also requires an index match) is false; the
        # claim itself is kept as separate evidence.
        self.assertTrue(gas[3]["resolved"])
        self.assertFalse(gas[3]["detail"]["manifest_resolved"])
        self.assertTrue(gas[5]["resolved"])
        self.assertTrue(gas[9]["resolved"])
        self.assertFalse(gas[7]["resolved"])
        proposals = ledger["proposals"]
        self.assertFalse(any("Code.gs:3" in " ".join(p["evidence"]) for p in proposals))
        self.assertFalse(any("Code.gs:9" in " ".join(p["evidence"]) for p in proposals))
        self.assertTrue(
            any(
                p["reason"].startswith("参照するタブが構造の入力にありません")
                and "Code.gs:5" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        self.assertTrue(
            any("未確認の表記" in p["reason"] and "Code.gs:7" in " ".join(p["evidence"]) for p in proposals)
        )
        self.assertFalse(
            any(
                p["reason"].startswith("参照するタブが構造の入力にありません")
                and "Code.gs:7" in " ".join(p["evidence"])
                for p in proposals
            )
        )

    def test_full_names_are_real_and_duplicate_book_rejected(self):
        # Document-local numbered labels are no longer a supported form, so
        # there is no per-input numbered matching to keep apart any more.
        both = {
            "format_version": 2,
            "disclosure": "limited",
            "spreadsheets": [
                {"spreadsheet_id": "<spreadsheet-aaaa1111>", "sheets": [{"name": "シート_111111", "sheet_id": 0}]},
                {"spreadsheet_id": "<spreadsheet-aaaa1111>", "sheets": []},
            ],
        }
        code, _ledger, _out = self.run_custom(structures=[self.write_json("dup.json", both)])
        self.assertEqual(code, 2)

        full = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "sheets": [
                        {
                            "name": "明細",
                            "sheet_id": 0,
                            "dependencies": [
                                {"reference": "シート1", "ranges": ["A1"]},
                                {"reference": "シート2", "ranges": ["B1"]},
                            ],
                        },
                        {"name": "シート1", "sheet_id": 1},
                    ],
                }
            ],
        }
        repo = self.make_repo(
            "realnames",
            {
                "main.py": f'gc.open_by_key("{BOOK}").worksheet("シート1")\n'
                f'gc.open_by_key("{BOOK}").worksheet("シート2")\n'
            },
        )
        code, ledger, _out = self.run_custom(structures=[self.write_json("realnames.json", full)], repos=[repo])
        self.assertEqual(code, 0)
        missing = [p for p in ledger["proposals"] if p["reason"].startswith("参照するタブが構造の入力にありません")]
        evidence = " ".join(" ".join(p["evidence"]) for p in missing)
        self.assertIn("明細 -> シート2", evidence)
        self.assertIn("main.py:2", evidence)
        self.assertNotIn("明細 -> シート1", evidence)
        self.assertNotIn("main.py:1 worksheet", evidence)

    def test_python_creation_title_and_index_proposals(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [{"spreadsheet_id": BOOK, "sheets": [{"name": "シート甲", "sheet_id": 1}]}],
        }
        repo = self.make_repo(
            "createproposals",
            {
                "main.py": "import gspread\n"
                "gc = gspread.service_account()\n"
                f'gc.open_by_key("{BOOK}").add_worksheet("新規表")\n'
                f'gc.open_by_key("{BOOK}").insert_sheet("別の新規表")\n'
                f'gc.open_by_key("{BOOK}").get_worksheet(0)\n'
                'gc.open("タイトルブック")\n'
                f'gc.open_by_key("{BOOK}").worksheet("シート甲")\n'
            },
        )
        code, ledger, _out = self.run_custom(repos=[repo], structures=[self.write_json("create.json", doc)])
        self.assertEqual(code, 0)
        by_api = {}
        for entry in ledger["dependencies"]:
            if entry["kind"] == "python":
                by_api.setdefault(entry["api"], []).append(entry)
        proposals = ledger["proposals"]

        def reasons_for(api):
            lines = {e["line"] for e in by_api.get(api, [])}
            return [p for p in proposals if any(f"main.py:{line} {api}" in " ".join(p["evidence"]) for line in lines)]

        for api in ("add_worksheet", "insert_sheet"):
            found = reasons_for(api)
            self.assertEqual(len(found), 1, api)
            self.assertIn("新規タブを作成", found[0]["reason"])
            self.assertFalse(found[0]["reason"].startswith("参照するタブが構造の入力にありません"))
        indexed = reasons_for("get_worksheet")
        self.assertEqual(len(indexed), 1)
        self.assertIn("インデックス", indexed[0]["reason"])
        self.assertNotIn("タブ名が動的に決まる", indexed[0]["reason"])
        titled = reasons_for("open")
        self.assertEqual(len(titled), 1)
        self.assertIn("タイトル", titled[0]["reason"])
        self.assertNotIn("IDが設定や引数から", titled[0]["reason"])
        existing_line = by_api["worksheet"][0]["line"]
        self.assertFalse(any(f"main.py:{existing_line} worksheet" in " ".join(p["evidence"]) for p in proposals))

    def test_gas_manifest_aggregate_over_per_file_limit_is_accepted(self):
        refs = [
            {
                "file": "Code.gs",
                "line": 3,
                "api": "getSheetByName",
                "spreadsheet": BOOK,
                "target": "明細",
                "resolved": True,
            }
        ] * 10000
        manifest, _folder = self.make_gas("aggregate", {"Code.gs": "function f() {}\n"}, refs)
        self.assertGreater(manifest.stat().st_size, 1_000_000)
        code, ledger, _out = self.run_custom(manifests=[manifest])
        self.assertEqual(code, 0)
        self.assertEqual(ledger["summary"]["dependencies"], 10000)

    def test_keyed_pseudonym_book_and_tab_matched_get_no_proposal(self):
        keyed = "<spreadsheet-0123abcdef>"
        doc = {
            "format_version": 2,
            "disclosure": "limited",
            "extracted_at_utc": "2026-01-01T00:00:00Z",
            "spreadsheets": [
                {
                    "spreadsheet_id": "<spreadsheet-aaaa1111>",
                    "sheets": [
                        {
                            "name": "シート_aaa",
                            "sheet_id": 0,
                            "dependencies": [
                                # dependencies ranges are the origin cells holding
                                # the formula, never the IMPORTRANGE target tab.
                                {"reference": {"spreadsheet_id": keyed, "resolved": True}, "ranges": ["A1:A2"]}
                            ],
                        }
                    ],
                },
                {
                    "spreadsheet_id": keyed,
                    "named_ranges": [{"name": "名前付き範囲_zzz", "range": "シート_xxx!A1"}],
                    "sheets": [{"name": "シート_xxx", "sheet_id": 0}, {"name": "シート_yyy", "sheet_id": 1}],
                },
            ],
        }
        numbered = {
            "format_version": 2,
            "disclosure": "limited",
            "spreadsheets": [{"spreadsheet_id": "<spreadsheet-1>", "sheets": [{"name": "シート1", "sheet_id": 0}]}],
        }
        repo = self.make_repo(
            "pseudorepo",
            {
                "main.py": f'gc.open_by_key("{keyed}").worksheet("シート_xxx").get("A1")\n'
                f'gc.open_by_key("{keyed}").worksheet("シート_nope").get("A1")\n'
                'gc.open_by_key("<spreadsheet-1>").worksheet("シート1").get("A1")\n'
                f'gc.open_by_key("{BOOK}").worksheet("シート_xxx").get("A1")\n'
            },
        )
        manifest, _folder = self.make_gas(
            "pseudogas",
            {"Code.gs": "function f() {}\n"},
            [
                {
                    "file": "Code.gs",
                    "line": 3,
                    "api": "getSheetByName",
                    "spreadsheet": keyed,
                    "target": "シート_yyy",
                    "resolved": True,
                },
                {
                    "file": "Code.gs",
                    "line": 5,
                    "api": "getRangeByName",
                    "spreadsheet": keyed,
                    "target": "名前付き範囲_zzz",
                    "resolved": True,
                },
            ],
        )
        code, ledger, _out = self.run_custom(
            structures=[self.write_json("keyed.json", doc), self.write_json("numbered-src.json", numbered)],
            repos=[repo],
            manifests=[manifest],
        )
        self.assertEqual(code, 0)
        proposals = ledger["proposals"]
        evidence = [" ".join(p["evidence"]) for p in proposals]
        # Book and tab match the limited input: no insufficient-input proposal.
        self.assertFalse(any(p["target"] == keyed and "実IDを特定できません" in p["reason"] for p in proposals))
        self.assertFalse(any("main.py:1 get" in text for text in evidence))
        self.assertFalse(any("Code.gs:3" in text or "Code.gs:5" in text for text in evidence))
        # The same book with an absent tab is a missing tab, not insufficient input.
        self.assertTrue(
            any(
                p["target"] == keyed
                and p["reason"].startswith("参照するタブが構造の入力にありません")
                and "main.py:2 get" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        # The IMPORTRANGE row matches on the book alone and yields no proposal.
        self.assertFalse(any(p["target"] == keyed and "シート_aaa -> ?" in " ".join(p["evidence"]) for p in proposals))
        # Numbered (document-local) labels are unsupported: the numbered
        # input is not borrowed across inputs and its tabs are not judged
        # as pseudonyms, so the Python reference yields no proposal.
        self.assertFalse(any(p["target"] == "<spreadsheet-1>" for p in proposals))
        # A real ID is never inferred from the pseudonym input.
        self.assertTrue(
            any(p["target"] == BOOK and "入力不足" in p["reason"] and p["command"] is None for p in proposals)
        )

    def test_numbered_book_labels_from_two_documents_are_not_merged(self):
        # Numbered labels restart in each document, so the same label in two
        # inputs must not silently merge into one inventory: the ledger
        # refuses the duplicate instead of borrowing across inputs.
        def numbered(name, sheet):
            doc = {
                "format_version": 2,
                "disclosure": "limited",
                "spreadsheets": [{"spreadsheet_id": "<spreadsheet-1>", "sheets": [{"name": sheet, "sheet_id": 0}]}],
            }
            return self.write_json(name, doc)

        code, _ledger, _out = self.run_custom(
            structures=[numbered("one.json", "シート1"), numbered("two.json", "シート2")]
        )
        self.assertEqual(code, 2)

    def test_digits_only_keyed_book_matches_across_inputs(self):
        # Ten digits only is still a keyed (project-stable) label: hex digits
        # include digits, so the structure input and the Python reference
        # name the same book of the same project.
        digits = "<spreadsheet-0123456789>"
        sheet = "シート_" + "a" * 24
        doc = {
            "format_version": 2,
            "disclosure": "limited",
            "spreadsheets": [{"spreadsheet_id": digits, "sheets": [{"name": sheet, "sheet_id": 0}]}],
        }
        repo = self.make_repo("digitsrepo", {"main.py": f'gc.open_by_key("{digits}").worksheet("{sheet}").get("A1")\n'})
        code, ledger, _out = self.run_custom(structures=[self.write_json("digits.json", doc)], repos=[repo])
        self.assertEqual(code, 0)
        self.assertFalse(any(p["target"] == digits for p in ledger["proposals"]))

    def test_direct_structure_without_disclosure_judges_real_names(self):
        # A direct `structure` result has no disclosure field but real names;
        # the overview still lists a tab the sheets list omits (partial).
        doc = {
            "format_version": 2,
            "extracted_at_utc": "2026-01-01T00:00:00Z",
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "overview": [{"sheet": "明細", "sheet_id": 0}, {"sheet": "概要側タブ", "sheet_id": 1}],
                    "named_ranges": [{"name": "消費税率", "range": "'明細'!B1"}],
                    "sheets": [
                        {
                            "name": "明細",
                            "sheet_id": 0,
                            "dependencies": [
                                {"reference": "存在しない表", "ranges": ["A1"]},
                                {"reference": "概要側タブ", "ranges": ["B1"]},
                            ],
                        }
                    ],
                }
            ],
        }
        repo = self.make_repo(
            "directrepo",
            {
                "main.py": f'gc.open_by_key("{BOOK}").worksheet("無い表").get("A1")\n'
                f'gc.open_by_key("{BOOK}").worksheet("明細").get("A1")\n'
            },
        )
        manifest, _folder = self.make_gas(
            "directgas",
            {"Code.gs": "function f() {}\n"},
            [
                {
                    "file": "Code.gs",
                    "line": 3,
                    "api": "getRangeByName",
                    "spreadsheet": BOOK,
                    "target": "無い名前",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 5,
                    "api": "getSheetByName",
                    "spreadsheet": BOOK,
                    "target": "明細",
                    "resolved": True,
                },
            ],
        )
        code, ledger, _out = self.run_custom(
            structures=[self.write_json("direct.json", doc)], repos=[repo], manifests=[manifest]
        )
        self.assertEqual(code, 0)
        proposals = ledger["proposals"]
        missing = [p for p in proposals if p["reason"].startswith("参照するタブが構造の入力にありません")]
        evidence = " ".join(" ".join(p["evidence"]) for p in missing)
        self.assertIn("明細 -> 存在しない表", evidence)
        self.assertIn("main.py:1 get", evidence)
        self.assertNotIn("概要側タブ", evidence)
        self.assertNotIn("main.py:2 get", evidence)
        self.assertTrue(
            any(
                "名前付き範囲が構造の入力にありません" in p["reason"] and "Code.gs:3" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        self.assertFalse(any("Code.gs:5" in " ".join(p["evidence"]) for p in proposals))

    def test_masked_inventory_without_disclosure_does_not_judge_real_names(self):
        # Labels in the mask's generated shapes (10-hex book, 24-hex tab)
        # mark a masked inventory even without the disclosure field, so
        # real names are never judged against it.
        doc = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": "<spreadsheet-bbbb222222>",
                    "sheets": [
                        {
                            "name": "シート_0123456789abcdef01234567",
                            "sheet_id": 0,
                            "dependencies": [{"reference": "明細", "ranges": ["A1"]}],
                        }
                    ],
                }
            ],
        }
        repo = self.make_repo(
            "maskedrepo", {"main.py": 'gc.open_by_key("<spreadsheet-bbbb222222>").worksheet("明細").get("A1")\n'}
        )
        code, ledger, _out = self.run_custom(structures=[self.write_json("masked.json", doc)], repos=[repo])
        self.assertEqual(code, 0)
        self.assertEqual(ledger["proposals"], [])

    def test_direct_real_tab_starting_with_sheet_underscore_still_judged(self):
        # A real tab named シート_売上 is not a generated pseudonym: one such
        # tab must not disable missing-tab judgement for the whole book.
        doc = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": BOOK,
                    "named_ranges": [{"name": "消費税率", "range": "'明細'!B1"}],
                    "sheets": [{"name": "明細", "sheet_id": 0}, {"name": "シート_売上", "sheet_id": 1}],
                }
            ],
        }
        repo = self.make_repo(
            "underscorerepo",
            {
                "main.py": f'gc.open_by_key("{BOOK}").worksheet("無い表").get("A1")\n'
                f'gc.open_by_key("{BOOK}").worksheet("シート_売上").get("A1")\n'
            },
        )
        manifest, _folder = self.make_gas(
            "underscoregas",
            {"Code.gs": "function f() {}\n"},
            [
                {
                    "file": "Code.gs",
                    "line": 3,
                    "api": "getRangeByName",
                    "spreadsheet": BOOK,
                    "target": "無い名前",
                    "resolved": False,
                }
            ],
        )
        code, ledger, _out = self.run_custom(
            structures=[self.write_json("underscore.json", doc)], repos=[repo], manifests=[manifest]
        )
        self.assertEqual(code, 0)
        proposals = ledger["proposals"]
        self.assertTrue(
            any(
                p["reason"].startswith("参照するタブが構造の入力にありません")
                and "main.py:1 get" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        self.assertFalse(any("main.py:2 get" in " ".join(p["evidence"]) for p in proposals))
        self.assertTrue(
            any(
                "名前付き範囲が構造の入力にありません" in p["reason"] and "Code.gs:3" in " ".join(p["evidence"])
                for p in proposals
            )
        )

    def test_insert_and_unresolved_gas_refs_keep_book_proposal(self):
        repo = self.make_repo("bookless", {"main.py": f'gc.open_by_key("{OTHER_BOOK}").add_worksheet("新規表")\n'})
        manifest, _folder = self.make_gas(
            "booklessgas",
            {"Code.gs": "function f() {}\n"},
            [
                {
                    "file": "Code.gs",
                    "line": 3,
                    "api": "insertSheet",
                    "spreadsheet": OTHER_BOOK,
                    "target": "新規表",
                    "resolved": True,
                },
                {
                    "file": "Code.gs",
                    "line": 5,
                    "api": "getRange",
                    "spreadsheet": OTHER_BOOK,
                    "target": "〈未解決シート_abc〉",
                    "resolved": False,
                },
                {
                    "file": "Code.gs",
                    "line": 7,
                    "api": "getSheetByName",
                    "spreadsheet": OTHER_BOOK,
                    "target": "明細",
                    "resolved": True,
                },
            ],
        )
        code, ledger, _out = self.run_custom(repos=[repo], manifests=[manifest])
        self.assertEqual(code, 0)
        proposals = ledger["proposals"]

        def joined(predicate):
            return " ".join(" ".join(p["evidence"]) for p in proposals if predicate(p))

        self.assertTrue(any("insertSheet" in p["reason"] for p in proposals))
        self.assertIn("Code.gs:3", joined(lambda p: "insertSheet" in p["reason"]))
        self.assertIn("Code.gs:5", joined(lambda p: "未確認の表記" in p["reason"]))
        for line in ("Code.gs:3", "Code.gs:5", "Code.gs:7"):
            self.assertTrue(
                any(
                    p["command"]
                    and OTHER_BOOK in p["command"]
                    and "GASから参照するブック" in p["reason"]
                    and line in " ".join(p["evidence"])
                    for p in proposals
                ),
                line,
            )
        self.assertTrue(
            any(
                p["command"]
                and OTHER_BOOK in p["command"]
                and "Pythonから参照するブック" in p["reason"]
                and "main.py:1 add_worksheet" in " ".join(p["evidence"])
                for p in proposals
            )
        )

    def test_formula_groups_multi_cause_dynamic_warnings_kept(self):
        # Built from the real formula_groups output: A1 combines a
        # concatenated IMPORTRANGE with INDIRECT, A2 is IMPORTRANGE alone,
        # A3 is INDIRECT alone.
        from spsheet_get.structure import formula_groups
        from spsheet_get.structure import ranges as cell_ranges

        sheet = {"name": "集計", "sheet_id": 1}
        links, dynamic = formula_groups(
            sheet,
            [
                (1, 1, '=IMPORTRANGE("x"&A2,"B1")+INDIRECT("y"&C2)'),
                (2, 1, '=IMPORTRANGE("x"&A2,"B1")'),
                (3, 1, '=INDIRECT("z"&B2)'),
            ],
        )
        references = {}
        for ref, row, col in links:
            key = ("s", ref) if isinstance(ref, str) else ("j", json.dumps(ref, sort_keys=True, ensure_ascii=False))
            references.setdefault(key, {"reference": ref, "cells": []})["cells"].append((row, col))
        sheet["dependencies"] = [
            {"reference": item["reference"], "ranges": cell_ranges(item["cells"])} for item in references.values()
        ]
        sheet["dynamic_references"] = dynamic
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [{"spreadsheet_id": BOOK, "sheets": [sheet, {"name": "明細", "sheet_id": 2}]}],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("groups.json", doc)])
        self.assertEqual(code, 0)
        entries = ledger["dependencies"]
        imports = [e for e in entries if e["detail"]["category"] == "import"]
        # Compression is kept: one import row covers both import cells.
        self.assertEqual([e["detail"]["ranges"] for e in imports], [["A1:A2"]])
        a1_dynamic = [e for e in entries if e.get("range") == "A1" and e["detail"]["category"] == "dynamic"]
        self.assertEqual(len(a1_dynamic), 1)
        self.assertEqual(a1_dynamic[0]["sheet"], "集計")
        self.assertEqual(a1_dynamic[0]["detail"]["warnings"], ["IMPORTRANGE", "INDIRECT"])
        # The IMPORTRANGE-only cell keeps no row of its own (deduplication).
        self.assertFalse(any(e.get("range") == "A2" for e in entries))
        a3_dynamic = [e for e in entries if e.get("range") == "A3" and e["detail"]["category"] == "dynamic"]
        self.assertEqual([e["detail"]["warnings"] for e in a3_dynamic], [["INDIRECT"]])
        # No duplicate formula-issue rows for the deduplicated cells.
        self.assertFalse(
            any(e["detail"]["category"] == "formula-issue" and e.get("range") in ("A1", "A2", "A3") for e in entries)
        )
        proposals = ledger["proposals"]
        self.assertTrue(any("集計!A1" in " ".join(p["evidence"]) for p in proposals))
        self.assertTrue(any("集計!A3" in " ".join(p["evidence"]) for p in proposals))
        self.assertFalse(any("集計!A2" in " ".join(p["evidence"]) for p in proposals))

    def test_created_sheet_write_and_dynamic_range_reason(self):
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [{"spreadsheet_id": BOOK, "sheets": [{"name": "明細", "sheet_id": 0}]}],
        }
        fake = [
            {
                "line": 1,
                "column": 1,
                "book": BOOK,
                "book_title": None,
                "tab": "新規表",
                "range": "A1",
                "operation": "write",
                "method": "update",
                "resolved": True,
                "created_sheet": True,
            },
            {
                "line": 2,
                "column": 1,
                "book": OTHER_BOOK,
                "book_title": None,
                "tab": "新規表",
                "range": "A1",
                "operation": "write",
                "method": "update",
                "resolved": True,
                "created_sheet": True,
            },
            {
                "line": 3,
                "column": 1,
                "book": BOOK,
                "book_title": None,
                "tab": None,
                "range": None,
                "operation": "read",
                "method": "batchGet",
                "resolved": False,
            },
        ]
        with patch("spsheet_get.python_refs.analyze", return_value=fake):
            code, ledger, _out = self.run_custom(repos=[self.repo], structures=[self.write_json("created.json", doc)])
        self.assertEqual(code, 0)
        entries = [e for e in ledger["dependencies"] if e["kind"] == "python"]
        self.assertTrue(entries[0]["detail"]["created_sheet"])
        proposals = ledger["proposals"]
        # Writing to the just-created tab is not a missing tab.
        self.assertFalse(
            any(
                p["reason"].startswith("参照するタブが構造の入力にありません")
                and "main.py:1 update" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        self.assertTrue(
            any(
                "作成したタブへの参照" in p["reason"] and "main.py:1 update" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        # Other proposals are kept: the book without structure is still proposed.
        self.assertTrue(
            any(
                p["command"] and OTHER_BOOK in p["command"] and "main.py:2 update" in " ".join(p["evidence"])
                for p in proposals
            )
        )
        # A dynamic batch range gets a range reason, not a tab reason.
        dynamic_range = [p for p in proposals if "main.py:3 batchGet" in " ".join(p["evidence"])]
        self.assertEqual(len(dynamic_range), 1)
        self.assertIn("範囲が動的に決まる", dynamic_range[0]["reason"])
        self.assertNotIn("タブ名が動的に決まる", dynamic_range[0]["reason"])

    def test_api_dynamic_range_reason_distinguished_from_worksheet_tab(self):
        # values() API calls carry no tab: a dynamic range leaves sheet and
        # range both None and must get the range reason, while a worksheet
        # call with a dynamic tab (and a literal range) keeps the tab reason.
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [{"spreadsheet_id": BOOK, "sheets": [{"name": "明細", "sheet_id": 0}]}],
        }
        repo = self.make_repo(
            "apiranges",
            {
                "main.py": f'svc.spreadsheets().values().get(spreadsheetId="{BOOK}", range=dynamic_range)\n'
                f'svc.spreadsheets().values().update(spreadsheetId="{BOOK}", range=dynamic_range, values=[[1]])\n'
                f'svc.spreadsheets().values().append(spreadsheetId="{BOOK}", range=dynamic_range, values=[[1]])\n'
                f'gc.open_by_key("{BOOK}").worksheet(tab_name).get("A1")\n'
                f'gc.open_by_key("{BOOK}").worksheet(tab_name).append_row([1])\n'
            },
        )
        code, ledger, _out = self.run_custom(repos=[repo], structures=[self.write_json("apiranges.json", doc)])
        self.assertEqual(code, 0)
        proposals = ledger["proposals"]

        def reasons_for(evidence):
            return [p["reason"] for p in proposals if evidence in " ".join(p["evidence"])]

        for line, api in ((1, "get"), (2, "update"), (3, "append")):
            reasons = reasons_for(f"main.py:{line} {api}")
            self.assertEqual(len(reasons), 1, (line, reasons))
            self.assertIn("範囲が動的に決まる", reasons[0])
            self.assertNotIn("タブ名が動的に決まる", reasons[0])
        for line, api in ((4, "get"), (5, "append_row")):
            reasons = reasons_for(f"main.py:{line} {api}")
            self.assertEqual(len(reasons), 1, (line, reasons))
            self.assertIn("タブ名が動的に決まる", reasons[0])
            self.assertNotIn("範囲が動的に決まるため参照先の範囲を", reasons[0])

    def test_importrange_only_dynamic_warning_kept_on_import_row(self):
        # From the real formula_groups: A1 wraps INDIRECT in IMPORTRANGE,
        # A2 concatenates the IMPORTRANGE URL. A2's dynamic row dedupes into
        # the import row, which must keep the warning and the cell ranges.
        from spsheet_get.structure import formula_groups
        from spsheet_get.structure import ranges as cell_ranges

        sheet = {"name": "集計", "sheet_id": 1}
        links, dynamic = formula_groups(
            sheet,
            [(1, 1, '=IMPORTRANGE(INDIRECT("元"),"B1")'), (2, 1, '=IMPORTRANGE("https://example.invalid/" & A1,"B1")')],
        )
        references = {}
        for ref, row, col in links:
            key = ("s", ref) if isinstance(ref, str) else ("j", json.dumps(ref, sort_keys=True, ensure_ascii=False))
            references.setdefault(key, {"reference": ref, "cells": []})["cells"].append((row, col))
        sheet["dependencies"] = [
            {"reference": item["reference"], "ranges": cell_ranges(item["cells"])} for item in references.values()
        ]
        sheet["dynamic_references"] = dynamic
        doc = {
            "format_version": 2,
            "disclosure": "full",
            "spreadsheets": [{"spreadsheet_id": BOOK, "sheets": [sheet, {"name": "明細", "sheet_id": 2}]}],
        }
        code, ledger, _out = self.run_custom(structures=[self.write_json("importwarn.json", doc)])
        self.assertEqual(code, 0)
        entries = ledger["dependencies"]
        imports = [e for e in entries if e["detail"]["category"] == "import"]
        self.assertEqual([e["detail"]["ranges"] for e in imports], [["A1:A2"]])
        self.assertEqual(imports[0]["detail"].get("warnings"), ["IMPORTRANGE"])
        self.assertEqual(imports[0]["detail"]["origin_sheet"], "集計")
        # A1 names two causes (IMPORTRANGE and INDIRECT), so its dynamic row
        # is kept with both warnings; the concatenated A2 dedupes into the
        # import row above, which now carries the IMPORTRANGE warning.
        a1_dynamic = [e for e in entries if e["detail"]["category"] == "dynamic"]
        self.assertEqual(
            [(e["range"], e["detail"]["warnings"]) for e in a1_dynamic], [("A1", ["IMPORTRANGE", "INDIRECT"])]
        )
        self.assertFalse(any(e.get("range") == "A2" for e in entries))
        self.assertFalse(
            any(e["detail"]["category"] == "formula-issue" and e.get("range") in ("A1", "A2") for e in entries)
        )
        proposals = ledger["proposals"]
        self.assertFalse(any("集計!A2" in " ".join(p["evidence"]) for p in proposals))


if __name__ == "__main__":
    unittest.main()
