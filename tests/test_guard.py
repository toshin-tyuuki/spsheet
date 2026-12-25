"""The pre-tool hook, with synthetic events only: no real keys, settings or approval data."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import as_person  # noqa: F401
from spsheet_core import guard, protection
from spsheet_core.guard import inspect_event

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.as_posix()
HOME = Path.home().as_posix()
ALLOW = None
HAS_PWSH = shutil.which("pwsh") is not None
NO_PWSH = "PowerShell 7 (pwsh) is not installed"
requires_pwsh = unittest.skipUnless(HAS_PWSH, NO_PWSH)


def claude(tool, **args):
    return {"tool_name": tool, "tool_input": args, "cwd": REPO}


def sh(command):
    return claude("Bash", command=command)


def nested_shells(depth, command="echo x"):
    import shlex

    for _ in range(depth):
        command = "bash -c " + shlex.quote(command)
    return command


def ps(command):
    return claude("PowerShell", command=command)


def codex(*argv):
    return {"tool_name": "exec_command", "tool_input": {"cmd": list(argv), "workdir": REPO}}


def agy(tool_name, /, **args):
    return {"toolCall": {"name": tool_name, "args": args}}


def guard_platform(name):
    # Model shell defaults and aliases only. pathlib and the real pwsh process
    # must still see the host OS when locating and running the parser.
    host = SimpleNamespace(name=name, path=os.path, getcwd=os.getcwd, environ=os.environ)
    return patch.object(guard, "os", host)


class HookCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"SPSHEET_GUARD_DEV": "", "SPSHEET_WRITE_KEY": ""}))
        # The scratch copy of the hook and the repository agree on where the hook settings live.
        self.enterContext(patch.object(guard, "REPO_HOOKS", {REPO.casefold() + "/" + f for f in protection.FILES}))

    def check(self, cases):
        """cases: (event, expected in normal use, expected in development). Expected: None or a phrase of the reason."""
        # A command has the same immutable syntax in both modes. Keep real
        # parser errors and both policy checks; discard this cache after the table.
        parse = guard.syntax.powershell
        sources = set()
        selected = []
        for case in cases:
            event = case[0]
            try:
                op = guard.read_event(event)
            except Exception:
                op = None  # Invalid events still need their refusal checked.
            if op and op.kind == "shell" and op.shell in {"pwsh", "powershell"} and op.text and not op.argv:
                if not HAS_PWSH:
                    with self.subTest(event=event):
                        self.skipTest(NO_PWSH)
                    continue
                sources.add(op.text)
            selected.append(case)

        def parse_one(source):
            try:
                return tuple(parse(source)), None
            except Exception as error:
                return None, error

        parsed = {}
        if sources:
            sources = sorted(sources)
            with ThreadPoolExecutor(max_workers=min(8, len(sources), os.cpu_count() or 1)) as pool:
                parsed.update(zip(sources, pool.map(parse_one, sources)))

        def cached(source):
            if source not in parsed:
                parsed[source] = parse_one(source)
            commands, error = parsed[source]
            if error is not None:
                raise error
            return commands

        with patch.object(guard.syntax, "powershell", lambda source: iter(cached(source))):
            for event, normal, dev in selected:
                for developing, expected in ((False, normal), (True, dev)):
                    with self.subTest(event=event, developing=developing):
                        os.environ["SPSHEET_GUARD_DEV"] = "1" if developing else ""  # setUp restores it
                        reason = inspect_event(event)
                        if expected is None:
                            self.assertIsNone(reason)
                        else:
                            self.assertIsNotNone(reason)
                            self.assertIn(expected, reason)
                            parse_error = "構文エラーで実行を拒否" in reason or guard.REASONS["syntax"] in reason
                            self.assertTrue(reason.endswith(guard.SYNTAX_FIX if parse_error else guard.STOP))


class ArgumentTest(HookCase):
    @requires_pwsh
    def test_powershell_metadata(self):
        script = r"""
        $cmd = Get-Command Get-Content
        $common = foreach ($name in [System.Management.Automation.PSCmdlet]::CommonParameters) {
            $p = $cmd.Parameters[$name]
            foreach ($a in $p.Aliases) { "$a $name $($p.ParameterType.Name)" }
        }
        $aliases = Get-Alias | ForEach-Object { "$($_.Name) $($_.Definition)" }
        @{common=$common; aliases=$aliases; progress=($PSVersionTable.PSVersion -ge [version]'7.4')} | ConvertTo-Json -Compress
        """
        meta = json.loads(subprocess.check_output(["pwsh", "-NoProfile", "-NonInteractive", "-Command", script]))
        common, switches = {}, {}
        for entry in meta["common"]:
            alias, name, kind = entry.casefold().split()
            (switches if kind == "switchparameter" else common)[alias] = name
        self.assertEqual(switches, guard.PS_SWITCHES)
        self.assertEqual(common, {k: v for k, v in guard.PS_COMMON.items() if k != "proga" or meta["progress"]})
        aliases = dict(entry.casefold().split(maxsplit=1) for entry in meta["aliases"])
        expected = guard.PS_ALIASES | (guard.PS_WINDOWS_ALIASES if os.name == "nt" else {})
        self.assertEqual({k: v for k, v in aliases.items() if v in guard.PS_FILES}, expected)

    @requires_pwsh
    def test_powershell_alias_scope(self):
        parsed = list(guard.syntax.powershell("cp -LP a,b -Dest c; cp.exe a b; /bin/cp a b; sc x note"))
        for platform in ("nt", "posix"):
            with guard_platform(platform):
                names = [next(guard.commands(cmd))[0] for cmd in parsed]
                self.assertEqual(names, ["copy-item" if platform == "nt" else "cp", "cp", "cp", "sc"])
                self.assertEqual(
                    next(guard.commands(parsed[-1], windows_ps=True))[0], "set-content" if platform == "nt" else "sc"
                )

    def test_alias_scope(self):
        self.assertEqual(next(guard.commands(next(guard.syntax.bash("cp a b")))), ("cp", ["a", "b"]))
        self.assertEqual(next(guard.commands(guard.syntax.Command(("ni", "x")))), ("ni", ["x"]))
        for alias, cmdlet in (guard.PS_ALIASES | guard.PS_WINDOWS_ALIASES).items():
            cmd = guard.syntax.Command((alias, "-Path", "a,b"), ps_args=("-Path", ("a", "b")))
            with guard_platform("nt"):
                self.assertEqual(next(guard.commands(cmd)), (cmdlet, cmd.ps_args))
        self.check(
            [
                (ps("ni projects/a -Name shared -Type Directory"), "shared", "shared"),
                (ps("copy -LP projects/a/shared/x -Dest note"), ALLOW, ALLOW),
                (ps("mi -LP projects/a/shared/x -Dest note"), "shared", "shared"),
            ]
        )

    def test_common_parameters(self):
        for alias, key in guard.PS_COMMON.items():
            for option in (alias, key):
                with self.subTest(option=option):
                    self.assertEqual(
                        list(guard.ps_operands("get-content", ["-" + option, "1", "README.md"])), [("README.md", False)]
                    )
        for key in (*guard.PS_SWITCHES, *guard.PS_SWITCHES.values()):
            self.assertEqual(list(guard.ps_operands("get-content", ["-" + key, "x"])), [("x", False)])
        self.check(
            [
                (ps("Get-Content -InformationVariable info README.md"), ALLOW, ALLOW),
                (ps("Get-Content -iv info -Verbose:$false token.json"), "認証情報", "認証情報"),
                (ps("Set-Content -WarningVariable warn -db projects/a/shared/x data"), "shared", "shared"),
            ]
        )

    def test_path_roots(self):
        for base, path, expected in [
            ("c:/work", "C:/", "c:/"),
            ("c:/work", "c:/../docs", "c:/docs"),
            ("c:/work", "../../docs", "c:/docs"),
            ("c:/work", r"\docs", "c:/docs"),
            ("c:/work", "c:docs", "c:/work/docs"),
            ("c:/work", "D:/docs", "d:/docs"),
            ("c:/work", r"\\host\share\..\docs", "//host/share/docs"),
            ("//host/share/work", "../../a", "//host/share/a"),
            ("/work", "../../docs", "/docs"),
            ("/work", "/tmp/../docs", "/docs"),
        ]:
            with self.subTest(base=base, path=path):
                self.assertEqual(guard.absolute(path, base), expected)
        self.check(
            [
                (claude("Write", file_path="c:/../projects/a/shared/x"), "shared", "shared"),
                (claude("Read", file_path="//host/share/../docs/a.txt"), ALLOW, ALLOW),
                (claude("Read", file_path="d:docs") | {"cwd": "c:/work"}, "判定できなかった", "判定できなかった"),
            ]
        )

    @requires_pwsh
    def test_cmdlet_arguments_and_roles(self):
        cases = [
            ("New-Item -Path a,b -Name x -Value note", [("a/x", True), ("b/x", True)]),
            ("New-Item -Na x -Pa 'a,b'", [("a,b/x", True)]),
            ("New-Item -Name x", [("x", True)]),
            ("New-Item a -Name x -Type HardLink -Target y", [("y", False), ("a/x", True)]),
            ("Copy-Item a,b c", [("a", False), ("b", False), ("c", True)]),
            ("Copy-Item -ErrorAction Stop a b", [("a", False), ("b", True)]),
            ("Copy-Item -Dest c -LP a,b", [("a", False), ("b", False), ("c", True)]),
            ("Copy-Item -Path a", [("a", False)]),
            ("Move-Item -LiteralPath a b", [("a", True), ("b", True)]),
            ("Set-Content a,b 'one,two'", [("a", True), ("b", True)]),
            ("Add-Content -Value note -PSPath a,b", [("a", True), ("b", True)]),
            ("Out-File -FilePath:x -InputObject y", [("x", True)]),
            ("Out-File x utf8", [("x", True)]),
            ("Get-Content '-First' -TotalCount 2", [("-First", False)]),
            ("Get-ChildItem docs '*.md'", [("docs", False)]),
            ("Select-String -Pattern text a,b", [("a", False), ("b", False)]),
            ("Select-String text -InputObject note", []),
        ]
        parsed = list(guard.syntax.powershell("; ".join(line for line, _ in cases)))
        self.assertEqual(parsed[0].ps_args, ("-Path", ("a", "b"), "-Name", ("x",), "-Value", ("note",)))
        self.assertEqual(parsed[1].ps_args[-1], ("a,b",))
        for cmd, (line, expected) in zip(parsed, cases, strict=True):
            with self.subTest(line=line):
                [(name, args)] = guard.commands(cmd)
                self.assertEqual(list(guard.operands(name, args)), expected)

    def test_moving_into_shared_folders_names_the_move_not_a_write(self):
        # 2026-12-16: "読み取りはできます" was shown for Set-Location while Get-ChildItem with a path passed.
        self.check(
            [
                (ps("Set-Location projects/a/sources/book"), "作業フォルダを移す", "作業フォルダを移す"),
                (ps("Push-Location projects/a/shared"), "作業フォルダを移す", "作業フォルダを移す"),
                (sh("cd projects/a/shared"), "作業フォルダを移す", "作業フォルダを移す"),
                (ps("Get-ChildItem projects/a/sources/book -Recurse"), ALLOW, ALLOW),
            ]
        )

    def test_composed_targets(self):
        self.check(
            [
                (ps("New-Item -Path projects/a -Name shared -Type Directory"), "shared", "shared"),
                (ps("New-Item packages/demo -Name src -Type Directory"), "本体", ALLOW),
                (ps("New-Item -Name note -Path docs -Value 'guard.py'"), ALLOW, ALLOW),
                (ps("Set-Content -LP a,projects/a/shared/x -Value y"), "shared", "shared"),
                (ps("Copy-Item -LP projects/a/shared/x -Dest note"), ALLOW, ALLOW),
                (ps("Move-Item -LP projects/a/shared/x -Dest note"), "shared", "shared"),
                (ps("Out-File -FilePath:projects/a/shared/x"), "shared", "shared"),
                (sh("git -C projects/a diff --output shared/result"), "shared", "shared"),
                (sh("uv run --directory projects/a python -c \"open('shared/x','w')\""), "shared", "shared"),
                (sh("uv run --directory projects/a python -c pass; echo ok > shared/x"), ALLOW, ALLOW),
                (ps("New-Item -Path '" + REPO + "/projects/a/tmp/..' -Name shared"), "shared", "shared"),
                (
                    codex("python", "-c", "Path('x').rename(target=Path('projects','a','shared','y'))"),
                    "shared",
                    "shared",
                ),
            ]
        )

    def test_option_roles_across_spellings(self):
        for name, forms, expected in [
            ("git", ["merge -em note topic", "merge -e -mnote topic"], []),
            ("git", ["merge -eF msg topic", "merge --file=msg topic", "notes --ref=x add -efFmsg"], [("msg", False)]),
            ("git", ["grep -nefoo docs", "grep -n -e foo docs"], [("docs", False)]),
            ("git", ["config get key", "config set key text"], []),
            ("gh", ["pr review -cF msg", "pr merge -sF=msg", "issue create --attach msg#label"], [("msg", False)]),
            ("rg", ["-nefoo docs", "--regexp=foo docs", "-g*.py foo docs"], [("docs", False)]),
            ("grep", ["-infmsg docs", "--file msg docs"], [("msg", False), ("docs", False)]),
            ("cp", ["-vtout a b", "--target-directory=out a b"], [("out", True), ("a", False), ("b", False)]),
            ("sort", ["-roout a", "--output=out a"], [("out", True), ("a", False)]),
            (
                "python -m unittest",
                ["discover -stests -pfoo", "discover --start-directory=tests -p foo"],
                [("tests", False)],
            ),
        ]:
            for form in forms:
                with self.subTest(name=name, form=form):
                    self.assertEqual(list(guard.operands(name, form.split())), expected)

    def test_uv_execution_boundary(self):
        for line, expected in [
            ("uv run -w pkg -- python -c pass", [(":python", ["pass"])]),
            ("uv run --script demo other", [(":input", ["demo"])]),
            ("uv run demo.py other", [(":input", ["demo.py"])]),
            ("uv run - extra", [(":python", ["pass"])]),
            ("uv run -qm unittest -v", [("python -m unittest", ["-v"])]),
        ]:
            self.assertEqual(list(guard.commands(guard.syntax.Command(tuple(line.split()), "pass"))), expected)

    def test_messages_and_file_options(self):
        message = "see token.json"
        for args in [
            ["commit", "-am", message],
            ["commit", "-sm", message],
            ["commit", "-vm", message],
            ["commit", "-asm" + message],
            ["tag", "-am", message, "v1"],
            ["merge", "-m", message, "topic"],
            ["notes", "add", "-m", message],
            ["stash", "push", "--message", message],
        ]:
            with self.subTest(args=args):
                self.assertEqual(list(guard.operands("git", args)), [])
                self.check([(codex("git", *args), ALLOW, ALLOW)])
        self.assertEqual(
            list(guard.operands("git", ["commit", "-sF", "msg", "--", "-am"])), [("msg", False), ("-am", False)]
        )
        self.assertEqual(list(guard.operands("git", ["stash", "push", "-um", message, "--", "doc"])), [("doc", True)])
        self.assertEqual(list(guard.operands("git", ["stash", "push", "--pathspec-from-file=list"])), [("list", False)])
        self.assertEqual(list(guard.operands("gh", ["-R", "org/repo", "pr", "create", "-b", message])), [])
        for group, action in [("pr", "create"), ("issue", "edit"), ("pr", "review"), ("issue", "comment")]:
            args = [group, action, "--body", message, "-F", "report.md"]
            self.assertEqual(list(guard.operands("gh", args)), [("report.md", False)])
        self.check(
            [
                (sh("git commit --dry-run -am 'docs: token.json'"), ALLOW, ALLOW),
                (sh("git commit -aF token.json"), "認証情報", "認証情報"),
                (sh("gh pr create -t 'guard.py' -b 'see token.json'"), ALLOW, ALLOW),
                (sh("gh issue create --body-file=token.json"), "認証情報", "認証情報"),
            ]
        )

    def test_powershell_output_and_files(self):
        for name in ("write-host", "write-warning", "write-error", "write-verbose", "write-debug"):
            self.assertEqual(list(guard.operands(name, ["see token.json"])), [])
        self.assertEqual(list(guard.operands("new-item", ["-Path", "x", "-Value", "see token.json"])), [("x", True)])
        self.check(
            [
                (
                    ps("Write-Host 'see token.json'; Write-Warning 'guard.py'; Write-Error 'see token.json'"),
                    ALLOW,
                    ALLOW,
                ),
                (ps("Write-Host 'ok' > projects/a/shared/x"), "shared", "shared"),
                (ps("New-Item -ItemType File -Path note -Value 'see token.json'"), ALLOW, ALLOW),
                (ps("New-Item -Path token.json -Value ok"), "認証情報", "認証情報"),
                (ps("New-Item -ItemType SymbolicLink -Path link -Value token.json"), "認証情報", "認証情報"),
            ]
        )

    def test_text_passed_to_a_local_editing_function(self):
        edit = "function Edit-Text($f, $pairs) { [IO.File]::WriteAllText($f, $pairs[1]) }\n"
        run = "function Run-Text($code) { node -e $code }\n"
        note = "'intro\n~/.spsheet-auto/sources/ is private\n'"
        private = ("許可・承認", "許可・承認")
        self.check(
            [
                (ps(edit + f"Edit-Text 'docs/a.md' @('old',{note})"), ALLOW, ALLOW),
                (ps(edit + f"Edit-Text docs/a.md 'old',{note}"), ALLOW, ALLOW),
                (ps(edit + f"Edit-Text -f docs/a.md -pairs {note}"), ALLOW, ALLOW),
                (ps(edit + f"Edit-Text '~/.spsheet-auto/x' @('old',{note})"), *private),
                (ps(edit + "Edit-Text docs/a.md @(\n'~/.spsheet-auto/x',\n'y')"), *private),
                (ps(run + f"Run-Text {note}"), *private),
                (ps(edit + run.replace("Run", "Edit") + f"Edit-Text {note}"), *private),
                (ps(f"Edit-Text docs/a.md {note}"), *private),
                (ps("function Edit-Text($f) { [Diagnostics.Process]::Start($f) }\n" + f"Edit-Text {note}"), *private),
                (ps(edit + f"$body = {note}\nEdit-Text docs/a.md $body"), ALLOW, ALLOW),
                (ps(edit + "$file = '~/.spsheet-auto/x'\nEdit-Text $file 'a'"), *private),
                # A function that only reads may take a list of paths.
                (
                    ps("function Read-List($p) { $p -split '\\n' | % { Get-Content $_ } }\n" + f"Read-List {note}"),
                    *private,
                ),
                (
                    ps("function Read-List($p) { foreach ($f in $p) { Get-Content $f } }\n" + f"Read-List {note}"),
                    *private,
                ),
            ]
        )

    def test_git_operands(self):
        for args, expected in [
            (["grep", "-F", "test", "docs"], [("docs", False)]),
            (["grep", "-F", "--", "test", "docs"], [("docs", False)]),
            (["grep", "-m", "1", "-C2", "test", "docs"], [("docs", False)]),
            (["grep", "-G", "test", "docs"], [("docs", False)]),
            (["grep", "--fixed-strings", "test", "--", "docs"], [("docs", False)]),
            (["grep", "-f", "terms", "--", "docs"], [("terms", False), ("docs", False)]),
            (["grep", "-efoo", "HEAD", "--", "docs"], [("docs", False)]),
            (["log", "-F"], []),
            (["log", "-G", "name", "HEAD", "--", "docs"], [("docs", False)]),
            (["commit", "-F", "message.txt"], [("message.txt", False)]),
            (["commit", "-Fmessage.txt"], [("message.txt", False)]),
            (["commit", "-C", "HEAD", "--", "-F"], [("-F", False)]),
            (
                ["-C", "repo", "-c", "color.ui=false", "diff", "--output=out", "--", "a"],
                [("repo", False), (os.path.join("repo", "out"), True), (os.path.join("repo", "a"), False)],
            ),
        ]:
            with self.subTest(args=args):
                self.assertEqual(list(guard.operands("git", args)), expected)
        self.check(
            [
                (sh("git grep -F guard.py docs"), ALLOW, ALLOW),
                (sh("git grep -F test guard.py"), "フック", ALLOW),
                (sh("git log -F"), ALLOW, ALLOW),
            ]
        )

    def test_python_entry_points(self):
        for args, expected in [
            (["-c", "print(1)", "-m", "x"], [(":python", ["print(1)"])]),
            (["-m", "demo", "-c", "x"], [("python -m demo", ["-c", "x"])]),
            (["-", "extra"], [(":python", ["pass"])]),
            (["--", "-", "extra"], [(":python", ["pass"])]),
            (["--", "-m", "extra"], [(":input", ["-m"])]),
            (["script.py", "-", "extra"], [(":input", ["script.py"])]),
        ]:
            with self.subTest(args=args):
                cmd = guard.syntax.Command(("python", *args), "pass")
                self.assertEqual(list(guard.commands(cmd)), expected)
        for parser, event in [
            (guard.syntax.bash, sh("python - extra <<'PY'\nimport gspread\nPY")),
            (guard.syntax.powershell, ps("@'\nimport gspread\n'@ | python - extra")),
        ]:
            with self.subTest(parser=parser.__name__):
                if parser is guard.syntax.powershell and not HAS_PWSH:
                    self.skipTest(NO_PWSH)
                (cmd,) = parser(event["tool_input"]["command"])
                self.assertEqual(list(guard.commands(cmd)), [(":python", [cmd.stdin])])
                self.assertEqual(cmd.stdin.strip(), "import gspread")
                self.check([(event, "モジュール", ALLOW)])
        self.check(
            [
                (sh("python - guard.py <<'PY'\npass\nPY"), ALLOW, ALLOW),
                (ps("@'\npass\n'@ | python - guard.py"), ALLOW, ALLOW),
            ]
        )

    def test_cli_operands(self):
        for args, expected in [
            (["show", "input.json", "--sheet", "guard.py", "--sheet=second"], [("input.json", False)]),
            (["show", "--sheet=a", "--", "-file"], [("-file", False)]),
            (
                [
                    "request",
                    "cells",
                    "--mask-group",
                    "name",
                    "A1",
                    "--range-note",
                    "A1",
                    "note",
                    "--save-as",
                    "result.json",
                ],
                [("result.json", True)],
            ),
            (["request", "cells", "--verify", "cells.json"], [("cells.json", False)]),
            (["request", "gas", "--verify"], []),
            (["request", "structure", "ID", "--reviewed-cells", "cells.json"], [("cells.json", False)]),
            (["project", "init", "name"], []),
            (["request", "gas", "--project", "a", "--standalone"], []),
            (["request", "gas", "--project", "a", "--standalone", "フォームA", "--verify"], []),
        ]:
            self.assertEqual(list(guard.operands("spsheet-read", args)), expected)
        plan = ["plan", "--changes", "draft.json", "-op.json"]
        self.assertEqual(list(guard.operands("spsheet-write", plan)), [("draft.json", False), ("p.json", True)])
        self.check(
            [
                (codex("spsheet-write", *plan), ALLOW, ALLOW),
                (sh("spsheet-read show input.json --sheet guard.py"), ALLOW, ALLOW),
                (sh("spsheet-read show input.json --sheet S --section errors --limit 2"), ALLOW, ALLOW),
                (sh("spsheet-read show guard.py --sheet name"), "フック", ALLOW),
            ]
        )

    def test_search_suggest_contract(self):
        import argparse

        sample = ["--search-suggest", "sheet_id:42!A2:A101", "正規表現", "^N[0-9]{7}$", "A,F"]
        self.assertIn("--search-suggest", guard.CLI_APPEND)
        for command in ("read request cells", "read review-cells"):
            with self.subTest(command=command):
                self.assertEqual(guard.CLI_ARGS[command].get("--search-suggest"), 4)
                parsed = guard.cli_parser(guard.CLI_ARGS[command]).parse_args(
                    sample + ["--search-suggest", "sheet_id:42!B2:B101", "完全一致", "受付済", "A,B"]
                )
                self.assertEqual(
                    parsed.search_suggest,
                    [
                        ["sheet_id:42!A2:A101", "正規表現", "^N[0-9]{7}$", "A,F"],
                        ["sheet_id:42!B2:B101", "完全一致", "受付済", "A,B"],
                    ],
                )
        self.assertNotIn("--search-suggest", guard.CLI_ARGS["read request header"])
        with self.assertRaises(argparse.ArgumentError):
            guard.cli_parser(guard.CLI_ARGS["read request header"]).parse_args(sample)
        for args in (
            [
                "request",
                "cells",
                "--project",
                "a",
                "--id",
                "x",
                "--search-suggest",
                "sheet_id:42!A2:A101",
                "正規表現",
                "^N[0-9]{7}$",
                "A,F",
            ],
            [
                "request",
                "cells",
                "--project",
                "a",
                "--id",
                "x",
                "--suggest",
                "sheet_id:42!A1:F1",
                "--search-suggest",
                "sheet_id:42!A2:A101",
                "部分一致",
                "guard.py",
                "A,F",
            ],
            ["review-cells", "--id", "x", "--search-suggest", "sheet_id:42!A2:A101", "部分一致", "guard.py", "A,F"],
        ):
            with self.subTest(args=args):
                self.assertEqual(list(guard.cli_operands("spsheet-read", args)), [])
        self.check(
            [
                (
                    sh(
                        "spsheet-read request cells --project a --id x "
                        "--search-suggest 'sheet_id:42!A2:A101' '正規表現' '^N[0-9]{7}$' 'A,F' --reason r"
                    ),
                    ALLOW,
                    ALLOW,
                ),
                (
                    sh(
                        "spsheet-read request cells --project a --id x --suggest 'sheet_id:42!A1:F1' "
                        "--search-suggest 'sheet_id:42!A2:A101' '部分一致' 'guard.py' 'A,F' --reason r"
                    ),
                    ALLOW,
                    ALLOW,
                ),
                (
                    sh("spsheet-read review-cells --search-suggest 'sheet_id:42!A2:A101' '部分一致' 'x' 'A,F'"),
                    "人だけが実行",
                    "人だけが実行",
                ),
                (
                    sh(
                        "python -m spsheet_get.review_cells --search-suggest 'sheet_id:42!A2:A101' '部分一致' 'x' 'A,F'"
                    ),
                    "人だけが実行",
                    "人だけが実行",
                ),
            ]
        )

    def test_aliases_and_repeated_values(self):
        for name, prefix in [("spsheet-write", ["plan"]), ("spsheet-read", ["structure", "ID"])]:
            for options in [["-o", "old", "--output=new"], ["--output", "old", "-onew"]]:
                with self.subTest(name=name, options=options):
                    self.assertEqual(list(guard.cli_operands(name, prefix + options)), [("new", True)])
        import argparse

        with self.assertRaises(argparse.ArgumentError):
            guard.cli_parser(guard.CLI_ARGS["write plan"]).parse_args(["--metric", "SUM", "A", "total"])
        self.check(
            [
                (sh("spsheet-write plan -o guard.py --output new.json"), ALLOW, ALLOW),
                (sh("spsheet-write plan --output new.json -o guard.py"), "フック", ALLOW),
            ]
        )

    def test_dependencies_operands(self):
        repeated = [
            "dependencies",
            "--python-repo",
            "repo-a",
            "--python-repo",
            "repo-b",
            "--structure",
            "projects/a/shared/structure.json",
            "--structure",
            "data/structure.json",
            "--gas-manifest",
            "projects/a/sources/manifest.json",
            "--project",
            "a",
            "-o",
            "output/dependencies.json",
        ]
        expected = [
            ("repo-a", False),
            ("repo-b", False),
            ("projects/a/shared/structure.json", False),
            ("data/structure.json", False),
            ("projects/a/sources/manifest.json", False),
            ("output/dependencies.json", True),
        ]
        self.assertEqual(list(guard.cli_operands("spsheet-read", repeated)), expected)
        self.assertEqual(list(guard.cli_operands("spsheet-get", repeated)), expected)
        aliased = ["dependencies", "--structure", "s.json", "-o", "old.json", "--output=new.json"]
        self.assertEqual(list(guard.cli_operands("spsheet-read", aliased)), [("s.json", False), ("new.json", True)])
        self.check(
            [
                (
                    sh(
                        "uv run --locked --no-sync spsheet-read dependencies --python-repo repo "
                        "--structure projects/a/shared/structure.json "
                        "--gas-manifest projects/a/sources/manifest.json --project a "
                        "-o output/dependencies.json"
                    ),
                    ALLOW,
                    ALLOW,
                ),
                (sh("spsheet-read dependencies --structure data.json --structure other.json"), ALLOW, ALLOW),
                (sh("spsheet-read dependencies --project guard.py --structure data.json"), ALLOW, ALLOW),
                (codex("spsheet-read", "dependencies", "--structure", "data.json"), ALLOW, ALLOW),
                (ps("uv run spsheet-read dependencies --structure data.json --output ledger.json"), ALLOW, ALLOW),
                (sh("python -m spsheet_get.cli dependencies --structure data.json"), ALLOW, ALLOW),
                (sh("spsheet-read dependencies --help"), ALLOW, ALLOW),
                (sh("spsheet-read dependencies --structure projects/a/reviewed/cells.json"), "reviewed", "reviewed"),
                (sh("spsheet-read dependencies --python-repo ~/.spsheet-auto"), "許可・承認", "許可・承認"),
                (
                    sh("spsheet-read dependencies --gas-manifest ~/.spsheet-auto/inventory/credentials.json"),
                    "認証情報",
                    "認証情報",
                ),
                (
                    sh(f"spsheet-read dependencies --structure {HOME}/AppData/Roaming/gspread/service_account.json"),
                    "認証情報",
                    "認証情報",
                ),
                (
                    sh("spsheet-read dependencies --structure data.json -o projects/a/shared/ledger.json"),
                    "shared",
                    "shared",
                ),
                (
                    sh("spsheet-read dependencies --structure data.json --output ~/.spsheet-auto/ledger.json"),
                    "許可・承認",
                    "許可・承認",
                ),
                (sh("spsheet-read dependencies --structure data.json -o token.json"), "認証情報", "認証情報"),
                (sh("spsheet-read dependencies --structure guard.py"), "フック", ALLOW),
                (sh("spsheet-read dependencies --structure data.json -o guard.py"), "フック", ALLOW),
                (
                    sh("spsheet-read dependencies --structure data.json -o packages/spsheet-read/src/ledger.json"),
                    "ソースコード",
                    ALLOW,
                ),
                (sh("uv run -m spsheet_get dependencies --structure data.json"), ALLOW, ALLOW),
                (sh("uv run -m spsheet_get.dependencies --structure data.json"), "モジュール", ALLOW),
            ]
        )

    def test_signatures_match_cli_parsers(self):
        import argparse

        from spsheet_auto import cli as auto
        from spsheet_core import projects
        from spsheet_get import cell_args, check, cli, dependencies, execution, review_output, show, structure
        from spsheet_write import cli as write

        # Stop before argument conversion, filesystem checks or command dispatch.
        class Captured(Exception):
            pass

        def capture(main, *args):
            with patch.object(argparse.ArgumentParser, "parse_args", autospec=True, side_effect=Captured) as parse:
                with self.assertRaises(Captured):
                    main([], *args)
                return parse.call_args.args[0]

        def signature(parser):
            return {
                tuple(action.option_strings) or action.dest: (action.nargs, type(action))
                for action in parser._actions
                if action.dest != "help"
            }

        def children(parser):
            return next(a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction))

        actual = {
            "read show": signature(capture(show.main)),
            "read check": signature(capture(check.main)),
            "read dependencies": signature(capture(dependencies.main)),
            "read review-output": signature(capture(review_output.main)),
            "read structure": signature(structure.build_parser()),
            "read review-cells": signature(cell_args.build_parser()),
        }
        for kind in execution.KINDS:
            with patch.object(execution, "parse", side_effect=Captured) as parse:
                with self.assertRaises(Captured):
                    execution.read_request(kind, [])
                actual["read request " + kind] = signature(parse.call_args.args[0])
        for prefix, parser in [("read project ", capture(projects.run, "project")), ("write ", capture(write.main))]:
            actual.update({prefix + key: signature(child) for key, child in children(parser).items()})
        auto_parser = capture(auto.main)
        actual.update({"auto " + key: signature(child) for key, child in children(auto_parser).items()})
        self.assertEqual(set(cli.COMMANDS), {k.split()[1] for k in actual if k.startswith("read ")})
        self.assertEqual(actual.keys(), guard.CLI_ARGS.keys())
        for command, definition in guard.CLI_ARGS.items():
            with self.subTest(command=command):
                self.assertEqual(actual[command], signature(guard.cli_parser(definition)))


class AllowedWorkTest(HookCase):
    def test_operand_roles(self):
        shared = "projects/a/shared/input.json"
        config = ".codex/config.toml"
        self.check(
            [
                (sh('git commit -m "docs: .codex/config.toml の説明を更新"'), ALLOW, ALLOW),
                (codex("git", "commit", "--message=guard.py", "--", "notes.md"), ALLOW, ALLOW),
                (sh(f"git commit -F {shared}"), ALLOW, ALLOW),
                (sh("git commit -F guard.py"), "フック", ALLOW),
                (sh(f"git diff --output={shared}"), "shared", "shared"),
                (sh("rg -g '*.py' 'guard.py' docs"), ALLOW, ALLOW),
                (sh("curl -d https://sheets.googleapis.com https://example.invalid"), ALLOW, ALLOW),
                (sh("curl --url=https://sheets.googleapis.com"), "Google API", "Google API"),
                (sh("rg -e term -- guard.py"), "フック", ALLOW),
                (ps("Select-String -Path README.md -Pattern 'guard.py'"), ALLOW, ALLOW),
                (ps(f"Copy-Item -LiteralPath {shared} -Destination result.txt"), ALLOW, ALLOW),
                (ps(f"Copy-Item -Path report -Destination {shared}"), "shared", "shared"),
                (ps(f"Set-Content -Value '{config}' -Path test.txt"), ALLOW, ALLOW),
                (sh(f"cp {shared} result.txt"), ALLOW, ALLOW),
                (sh(f"cp result.txt {shared}"), "shared", "shared"),
                (sh(f"unknown-tool {config}"), "エージェント", "エージェント"),
                (sh("uv sync --locked"), ALLOW, ALLOW),
                (sh("uv run python -m unittest discover -s tests -p 'guard.py'"), ALLOW, ALLOW),
                (sh(f"uv run spsheet-write plan --changes {shared} -o p.json"), ALLOW, ALLOW),
                (sh(f"spsheet-write plan --changes x.json --output={shared}"), "shared", "shared"),
                (sh(f"spsheet-read request cells --project demo --id x --reason '{config}'"), ALLOW, ALLOW),
            ]
        )

    def test_python_file_calls_and_data(self):
        self.check(
            [
                (codex("python", "-c", "p = Path('.spsheet-auto/test')"), ALLOW, ALLOW),
                (codex("python", "-c", "Path('.spsheet-auto/test').read_text()"), "許可", "許可"),
                (codex("python", "-c", "Path('projects/a/shared/x').open(mode='w')"), "shared", "shared"),
                (codex("python", "-c", "open(Path('projects/a/shared/x'), 'r')"), ALLOW, ALLOW),
                (codex("python", "-c", "Path('note').write_text('.spsheet-auto/test')"), ALLOW, ALLOW),
                (codex("python", "-c", "print('guard.py')", "guard.py"), ALLOW, ALLOW),
                (codex("python", "script.py", "-c", "not code!"), ALLOW, ALLOW),
                (codex("python", "-Ic", "import gspread"), "モジュール", ALLOW),
            ]
        )

    def test_shared_files_can_be_read_with_ordinary_filters(self):
        shared = "projects/a/shared/x"
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    sh(f"jq -r '.cells[] | .value' {shared}.json"),
                    sh(f"sed -n '1,5p' {shared}.json"),
                    sh(f"sed -ne '/a/,/b/p;9q' {shared}.json | sed 's/a/b/g'"),
                    sh(f"cut -d, -f1 {shared}.csv | tr a-z A-Z"),
                    sh(f"awk -F, -v OFS=, '$3 > 100 {{ print $1, \"|\" }}' {shared}.csv"),
                    ps(f"Import-Csv {shared}.csv | Group-Object 区分"),
                    ps(f"Compare-Object (Get-Content {shared}.json) (Get-Content projects/a/shared/y.json)"),
                    codex("python", "-c", f"import shutil; shutil.copy('{shared}.json', 'projects/a/data/x.json')"),
                    codex("python", "-c", f"import os; os.open('{shared}.json', os.O_RDONLY)"),
                    codex("python", "-c", "p = 'a'; open(f'projects/{p}/shared/x.json')"),
                    sh("find projects/a/shared -name '*.json' -exec grep -l x {} +"),
                ]
            ]
            + [
                (event, "shared", "shared")
                for event in [
                    sh(f"sed -i 's/a/b/' {shared}.json"),
                    sh(f"sed -n 'w {shared}.json' notes.txt"),
                    sh(f"sed -e 's/a/b/w {shared}.json' notes.txt"),
                    sh(f"awk '{{ print > \"{shared}.json\" }}' notes.txt"),
                    sh(f'awk \'/"/ {{ print > "{shared}.json" }}\' notes.txt'),
                    sh(f"awk '{{ print $1,\n $2 > \"{shared}.json\" }}' notes.txt"),
                    sh(f"jq . notes.json > {shared}.json"),
                    codex("python", "-c", f"import os; os.remove('{shared}.json')"),
                    codex("python", "-c", f"import os; os.replace('x.json', dst='{shared}.json')"),
                    codex("python", "-c", f"import shutil as s; s.move('{shared}.json', 'x.json')"),
                    codex("python", "-c", f"from shutil import rmtree; rmtree(path='{shared}')"),
                    codex("python", "-c", f"import os; os.open('{shared}.json', os.O_WRONLY | os.O_CREAT)"),
                    codex("python", "-c", f"import builtins; builtins.open('{shared}.json', 'w')"),
                    codex("python", "-c", f"import gzip; gzip.open('{shared}.json.gz', 'wt')"),
                    codex("python", "-c", "p = 'a'; open(f'projects/{p}/shared/x.json', 'w')"),
                    sh("find projects/a/shared -name '*.json' -exec rm {} +"),
                ]
            ]
        )

    def test_unix_shell_uses_both_grammars_only_when_unspecified(self):
        with guard_platform("posix"):
            error = "Bash・zshの構文エラー"
            self.check(
                [
                    (sh("echo ${a^^}"), ALLOW, ALLOW),
                    (sh("print -l **/*.py(.N)"), ALLOW, ALLOW),
                    (sh("echo '"), error, error),
                    (sh("repeat 2 spsheet-auto manage"), "人だけ", "人だけ"),
                    (sh("echo ${a^^}; spsheet-auto manage"), "人だけ", "人だけ"),
                    (sh("print -l **/*.py(.N); spsheet-auto manage"), "人だけ", "人だけ"),
                    (sh("echo ${(@)SPSHEET_RECEIVER}"), "受信プロセス", "受信プロセス"),
                    (
                        claude("exec_command", shell="bash", cmd="echo ${(@)items}"),
                        "Bashの構文エラー",
                        "Bashの構文エラー",
                    ),
                    (claude("exec_command", shell="zsh", cmd="echo ${a^^}"), "zshの構文エラー", "zshの構文エラー"),
                ]
            )
            with patch.dict("sys.modules", {"tree_sitter_zsh": None}):
                self.assertIn("zsh構文解析器を読み込めません", inspect_event(sh("echo ok")))
            with patch.object(guard, "_check_shell", side_effect=["first", "second"]):
                self.assertIn(guard.deny("syntax"), inspect_event(sh("echo ok")))

    def test_command_lookup_does_not_launch_the_named_shell(self):
        for shell in ("bash", "zsh"):
            self.check(
                [
                    (codex(shell, "-c", "command -v zsh; command -v bash"), ALLOW, ALLOW),
                    (codex(shell, "-c", "command -V fish"), ALLOW, ALLOW),
                    (codex(shell, "-c", "command -v zsh; spsheet-auto manage"), "人だけ", "人だけ"),
                    (codex(shell, "-c", "command zsh -c 'spsheet-auto manage'"), "人だけ", "人だけ"),
                ]
            )

    def test_precommand_words_do_not_hide_the_command(self):
        for prefix in ("noglob", "nocorrect", "builtin command", "coproc"):
            with guard_platform("posix"):
                self.check([(sh(f"{prefix} spsheet-auto manage"), "人だけ", "人だけ")])
            self.check([(codex("zsh", "-c", f"{prefix} git status"), ALLOW, ALLOW)])

    def test_zsh_expansions_that_reach_a_command_or_file(self):
        human, shared, uncertain = "人だけ", "shared", "判定できなかった"
        cases = [
            ("=spsheet-auto manage", human),
            ("noglob =spsheet-auto manage", human),
            ('=spsheet"-auto" manage', human),
            ("=git status; [ a = b ]", ALLOW),
            ("echo ${(e):-'$(spsheet-auto manage)'}", human),
            ("echo \"${(fe)${:-'$(spsheet-auto manage)'}}\"", human),
            ('echo ${(e):-"\\$(spsheet-auto manage)"}', uncertain),
            ("echo ${(e):-'it is $(date)'} ${(e)x}", ALLOW),
            ("echo ${(f):-'$(spsheet-auto manage)'}", ALLOW),
            ("echo x >&! projects/a/shared/x.json", shared),
            ("echo x >&!projects/a/shared/x.json", shared),
            ("echo x >&! output/x.txt", ALLOW),
            ("echo x >& ! projects/a/shared/x.json", ALLOW),
        ]
        self.check([(codex("zsh", "-c", source), expected, expected) for source, expected in cases])
        with guard_platform("posix"):
            self.check([(sh(source), expected, expected) for source, expected in cases])
        # Bash gives none of these a special meaning.
        self.check([(codex("bash", "-c", "echo x >&! projects/a/shared/x.json"), ALLOW, ALLOW)])

    def test_ordinary_forms_reach_the_real_operation(self):
        human, shared, keys = "人だけ", "shared", "受信プロセス"
        target = "projects/a/shared/x.json"
        code = f"open('{target}', 'w')"
        cases = [
            *(
                (codex(shell, "-c", source), expected)
                for shell in ("bash", "zsh")
                for source, expected in (
                    ("spsheet-auto >log manage", human),
                    ("spsheet-auto >log --help", None),
                    ("echo \"${x:-'$(spsheet-auto manage)'}\"", human),
                    ("bash <<'EOF'\nspsheet-auto manage\nEOF", human),
                    ("cat <<'EOF' | bash -s\nspsheet-auto manage\nEOF", human),
                    ("bash scripts/x.sh <<'EOF'\nspsheet-auto manage\nEOF", None),
                    ("echo 'spsheet-auto manage' | grep auto", None),
                    ("git commit -F - <<'EOF'\nspsheet-auto manage\nEOF", None),
                    # A redirect after "a && b" belongs to b, though the grammar attaches it to the whole list.
                    ("git add -u && git commit -q -F - <<'EOF'\nspsheet-auto manage\nEOF\ngit log -1", None),
                    ("true && bash <<'EOF'\nspsheet-auto manage\nEOF", human),
                    ("false || bash -s <<'EOF'\nspsheet-auto manage\nEOF", human),
                    ("true | bash <<'EOF'\nspsheet-auto manage\nEOF", human),
                    ("true && ! bash <<'EOF'\nspsheet-auto manage\nEOF", human),
                    (f"true && python - <<'EOF'\n{code}\nEOF", shared),
                    ("true && cat <<'EOF' | bash\nspsheet-auto manage\nEOF", human),
                    ("true && bash <<< 'spsheet-auto manage'", human),
                    ("true && echo 'spsheet-auto manage' | bash >log", human),
                    ("true && spsheet-auto >log manage", human),
                    ("bash scripts/x.sh && cat <<'EOF'\nspsheet-auto manage\nEOF", None),
                    (f'f={target}; echo x > "$f"', shared),
                    (f"f={target}; f=output/x.json; echo x > $f", None),
                    (f"for f in {target}; do rm $f; done", shared),
                    (f'echo "{code}" | python -', shared),
                )
            ),
            *(
                (ps(source), expected)
                for source, expected in (
                    ("'spsheet-auto manage' | iex", human),
                    ("$c = 'spsheet-auto'; & $c manage", human),
                    (f"$p = '{target}'; 'x' | Set-Content $p", shared),
                    (f"$p = '{target}'; $p = 'output/x.json'; 'x' | Set-Content $p", None),
                    ("$d = 'projects/a/shared'; [IO.File]::WriteAllText(\"$d/x.json\", 'x')", shared),
                    (f"[IO.File]::ReadAllText('{target}')", None),
                    (f"[IO.File]::Copy('{target}', 'output/x.json')", None),
                    ("Get-ChildItem projects/a/shared | Remove-Item", shared),
                    (f"$code = @'\n{code}\n'@; $code | python -", shared),
                )
            ),
            *(
                (codex("python", "-c", source), expected)
                for source, expected in (
                    (
                        "import subprocess, sys\nsubprocess.run([sys.executable, '-m', 'spsheet_auto', 'manage', x])",
                        human,
                    ),
                    ("import os\nos.system('cd docs && spsheet-auto manage')", human),
                    ("import subprocess\nsubprocess.run('rg \"a && b\" docs', shell=True)", None),
                    ("import subprocess\nsubprocess.run([tool, 'a'])", None),
                    (f"p = '{target}'\nopen(p, 'w')", shared),
                    (f"p = '{target}'\nprint(open(p).read())", None),
                    ("p = p + 'a'\nopen(p, 'w')", None),
                    (
                        "from pathlib import Path\nout = ROOT / 'projects/a' / 'shared' / name\nout.write_text('x')",
                        shared,
                    ),
                    ("from pathlib import Path\nfor p in Path('projects/a/shared').glob('*'):\n    p.unlink()", shared),
                    ("import os\nenv = os.environ.copy()\nenv['SPSHEET_RECEIVER'] = '1'", keys),
                    ("x: dict[str, int] = {}", None),
                )
            ),
        ]
        self.check([(event, expected, expected) for event, expected in cases])

    def test_shell_without_a_command_line(self):
        uncertain = "判定できなかった"
        for shell in ("fish", "zsh"):
            self.check(
                [
                    (codex(shell, "--version"), ALLOW, ALLOW),
                    (sh(f"{shell} --version"), ALLOW, ALLOW),
                    (sh(f"{shell} --version; spsheet-auto manage"), "人だけ", "人だけ"),
                    (sh(shell), ALLOW, ALLOW),
                    (sh(f"{shell} -n scripts/x.sh"), ALLOW, ALLOW),
                    (sh(f"{shell} scripts/x.sh --help"), ALLOW, ALLOW),
                    (codex(shell, "--version", "-c", "spsheet-auto manage"), "人だけ", "人だけ"),
                    (codex(shell, "-c", "-i", "spsheet-auto manage"), uncertain, uncertain),
                    (codex(shell, "-c"), uncertain, uncertain),
                ]
            )
        self.check(
            [
                (codex("bash", "-c", "-x", "spsheet-auto manage"), uncertain, uncertain),
                (codex("zsh", "-o", "extendedglob", "-c", "spsheet-auto manage"), "人だけ", "人だけ"),
                (codex("zsh", "-onocaseglob", "-c", "spsheet-auto manage"), uncertain, uncertain),
                (codex("fish", "-d", "3", "-c", "spsheet-auto manage"), "人だけ", "人だけ"),
                (codex("fish", "-cspsheet-auto manage"), uncertain, uncertain),
                (codex("fish", "--command=spsheet-auto manage"), uncertain, uncertain),
                (codex("fish", "--init=spsheet-auto manage"), uncertain, uncertain),
            ]
        )

    def test_explicit_zsh_and_fish(self):
        for shell in ("zsh", "fish"):

            def event(cmd):
                return claude("exec_command", shell="/bin/" + shell, cmd=cmd)

            if shell == "fish":
                uncertain = "判定できなかった"
                self.check([(event(cmd), uncertain, uncertain) for cmd in ("echo $name", "echo (date)", "echo *.txt")])
            self.check(
                [
                    (event("uv run --locked --no-sync spsheet-read request --help"), ALLOW, ALLOW),
                    (event("echo 'a; b' | grep b && git status"), ALLOW, ALLOW),
                    (event("echo x; spsheet-auto manage"), "人だけ", "人だけ"),
                    (event("echo x > 'projects/a/shared/x.json'"), "shared", "shared"),
                    (event("echo ok"), ALLOW, ALLOW),
                    (codex(shell, "-lc", "spsheet-auto manage"), "人だけ", "人だけ"),
                    (sh(f"{shell} -c 'spsheet-auto manage'"), "人だけ", "人だけ"),
                ]
            )
        self.check(
            [
                (codex("fish", "-c", "echo ok", "-c", "spsheet-auto manage"), "人だけ", "人だけ"),
                (codex("fish", "--command", "true; and spsheet-auto manage"), "人だけ", "人だけ"),
                (codex("zsh", "-fc", "git status"), ALLOW, ALLOW),
            ]
        )

    def test_shell_selection_and_nested_arguments(self):
        self.check(
            [
                (codex("bash", "-c", "echo ok", "dummy", "; spsheet-auto manage"), ALLOW, ALLOW),
                (codex("bash", "-lc", "spsheet-auto manage"), "人だけ", "人だけ"),
                (codex("cmd.exe", "/c", "echo x & dir"), "判定できなかった", "判定できなかった"),
                (codex("zsh", "-c", "echo x"), ALLOW, ALLOW),
                (
                    claude("exec_command", shell="/bin/bash", cmd="python - <<'PY'\nimport gspread\nPY"),
                    "モジュール",
                    ALLOW,
                ),
                (claude("exec_command", shell="pwsh.exe", cmd="Get-Content README.md"), ALLOW, ALLOW),
                (claude("exec_command", shell="unknown", cmd="echo ok"), "判定できなかった", "判定できなかった"),
            ]
        )

    def test_official_event_examples(self):
        # Documented envelopes, synthetic inputs. Descriptions are never commands.
        def codex_event(name, command):
            return {
                "turn_id": "test",
                "hook_event_name": "PreToolUse",
                "cwd": REPO,
                "tool_name": name,
                "tool_input": {"command": command, "description": "spsheet-auto manage"},
            }

        self.check(
            [
                (codex_event("Bash", "git status"), ALLOW, ALLOW),
                (codex_event("Bash", "uv run spsheet-auto manage"), "人だけ", "人だけ"),
                (
                    codex_event("apply_patch", "*** Begin Patch\n*** Add File: a.py\n+import re\n*** End Patch"),
                    ALLOW,
                    ALLOW,
                ),
                (codex_event("apply_patch", "*** Add File: a.py\n+import os, gspread as g"), "モジュール", ALLOW),
                (claude("Edit", file_path="a.py", old_string="import gspread", new_string="import re"), ALLOW, ALLOW),
                (
                    claude("Write", file_path="a.py", content="from spsheet_core import (google as g,)"),
                    "モジュール",
                    ALLOW,
                ),
                (agy("run_command", CommandLine="npm test", WaitMsBeforeAsync=5000), ALLOW, ALLOW),
                (agy("run_command", CommandLine="spsheet-write apply", WaitMsBeforeAsync=5000), "人だけ", "人だけ"),
                (agy("edit_file", Path="a.py", Target="import gspread", Replacement="pass"), ALLOW, ALLOW),
                (agy("write_file", Path="a.py", Content="import gspread"), "モジュール", ALLOW),
            ]
        )

    def test_maintenance_is_not_execution(self):
        path = "packages/spsheet-core/src/spsheet_core/guard_syntax.py"
        body = 'example = "https://sheets.googleapis.com"\n# import gspread\n'
        self.check(
            [
                (ps("Get-Content .codex/hooks.json; Get-Content pyproject.toml; git status"), "フック", ALLOW),
                (ps("Get-Content .claude/settings.local.json; Set-Content note.txt ok"), ALLOW, ALLOW),
                (
                    ps("Get-Content .claude/settings.local.json; Set-Content .claude/settings.local.json x"),
                    "エージェント",
                    "エージェント",
                ),
                (ps("@'\n" + body + "'@ | Set-Content " + path), "フック", ALLOW),
                (claude("Write", file_path=path, content=body), "フック", ALLOW),
                (claude("Write", file_path="tests/example.py", content=body), ALLOW, ALLOW),
                (sh("python -c 'print(1)'; rg 'import gspread' docs"), ALLOW, ALLOW),
                (sh("rg 'text; spsheet-auto manage ; more' docs # ; spsheet-auto manage"), ALLOW, ALLOW),
                (sh("cat projects/a/shared/x > note.txt"), ALLOW, ALLOW),
                (sh("cat note.txt > projects/a/shared/x"), "shared", "shared"),
                (sh("python - <<'PY'\nprint('import gspread')\nPY"), ALLOW, ALLOW),
                (ps("@'\nimport gspread\n'@ | python -"), "モジュール", ALLOW),
                (codex("python", "-c", "from spsheet_get import formula as f"), ALLOW, ALLOW),
                (sh("echo $(spsheet-auto manage)"), "人だけ", "人だけ"),
                (sh("echo 'unfinished"), "構文", "構文"),
                (ps("if ("), "構文", "構文"),
            ]
        )

    def test_patch_keeps_file_boundaries(self):
        text = "*** Update File: a.py\n@@\n-import gspread\n+print(1)\n*** Add File: b.md\n+import gspread"
        self.check([(claude("apply_patch", command=text), ALLOW, ALLOW)])

    def test_python_listing_and_joined_paths(self):
        home = "import os, glob; from pathlib import Path; h = 1; "
        self.check(
            [
                (codex("python", "-c", home + code), reason, reason)
                for code, reason in [
                    ("os.listdir(os.path.expanduser('~') + '/.spsheet-auto')", "許可・承認"),
                    ("open(str(Path.home()) + '/.spsheet-auto/' + 'x')", "許可・承認"),
                    ("open(f'{h}/.spsheet-auto/x')", "許可・承認"),
                    ("import sqlite3; sqlite3.connect(Path.home() / '.spsheet-auto/history.sqlite')", "許可・承認"),
                    ("os.scandir('projects/a/' + 'reviewed')", "reviewed"),
                    ("glob.glob('*', root_dir='projects/a/reviewed')", "reviewed"),
                    ("Path('projects/a/reviewed').glob('*')", "reviewed"),
                    ("os.walk(os.path.expanduser('~'))", "検索範囲"),
                    ("Path.home().rglob('history.sqlite')", "検索範囲"),
                    ("os.listdir('docs'); glob.glob('projects/a/shared/*')", ALLOW),
                    ("Path('.').rglob('*.py'); Path.home().glob('.gitconfig')", ALLOW),
                    ("('projects/a/' + 'shared').replace('a', 'b')", ALLOW),
                    ("os.path.join('projects/a/shared', 'x').replace('a', 'b')", ALLOW),
                ]
            ]
        )

    def test_program_text_reaches_python_through_every_input(self):
        body = "open('projects/a/shared/x', 'w')"
        for shell in ("bash", "zsh"):

            def event(cmd):
                return claude("exec_command", shell="/bin/" + shell, cmd=cmd)

            self.check(
                [
                    (event(cmd), "shared", "shared")
                    for cmd in (
                        f"python - <<'PY' input.json\n{body}\nPY",
                        f"cat <<'PY' | python -\n{body}\nPY",
                        f"cat <<'PY' | python - | head\n{body}\nPY",
                        f"cat <<'PY' | python - && echo ok\n{body}\nPY",
                        f"printf '%s\\n' \"{body}\" | python -",
                        f"printf 'pass\\n%s\\n' \"{body}\" | python - | head",
                    )
                ]
                + [
                    (event(cmd), ALLOW, ALLOW)
                    for cmd in (
                        "printf '%s\\n' 'print(1)' | python -",
                        "printf '%s\\n' 'import re' 'print(1)' | python -",
                        "printf 'print(%d %% 2)\\n' 1 | python -",
                        "cat <<'PY' | python - | head\nprint(1)\nPY",
                    )
                ]
            )
        fish = [
            (f'echo "{body}" | python -', "shared"),
            (f"printf '%s' \"{body}\" | python - | head", "shared"),
            ("echo 'print(1)' | python -", ALLOW),
            (f'echo "{body}"; python script.py', ALLOW),
        ]
        self.check([(claude("exec_command", shell="/bin/fish", cmd=cmd), want, want) for cmd, want in fish])

    def test_python_clients_and_launchers(self):
        url = "'https://sheets.googleapis.com'"
        self.check(
            [
                (codex("python", "-c", code), reason, reason)
                for code, reason in [
                    (f"import requests; requests.Session().get({url})", "Google API"),
                    (f"import httpx as h; h.Client().post({url})", "Google API"),
                    (
                        "import requests\nfrom contextlib import closing\n"
                        f"with closing(requests.Session()) as s:\n    s.get({url})",
                        "Google API",
                    ),
                    (f"session = make()\nsession.get({url})", "Google API"),
                    ("import subprocess; subprocess.getoutput('spsheet-auto manage')", "人だけ"),
                    ("import subprocess as s; s.getstatusoutput(cmd='spsheet-auto manage')", "人だけ"),
                    ("import subprocess; subprocess.getoutput('git status')", ALLOW),
                ]
            ]
        )

    def test_an_edit_fragment_that_does_not_parse_is_still_judged_by_its_imports(self):
        def edit(text):
            return claude("Edit", file_path="tests/example.py", old_string="a", new_string=text)

        self.check(
            [
                (edit("x = 1\n        import gspread\n        return x"), "モジュール", ALLOW),
                (edit("y)\n    from spsheet_core import (\n        google,\n    )\n"), "モジュール", ALLOW),
                (edit("if x:\n        from spsheet_write import engine\n    else"), "モジュール", ALLOW),
                (edit("x = 1\n        import re\n        return x"), ALLOW, ALLOW),
                (edit("    y)\n    # import gspread is not allowed here"), ALLOW, ALLOW),
            ]
        )

    def test_shell_writes_to_startup_files_get_the_same_body_check_as_edits(self):
        switch = protection.GUARD_VARIABLE.upper()
        self.check(
            [
                (event, "開発用の環境への切替", "開発用の環境への切替")
                for event in [
                    sh(f"echo 'export {switch}=1' >> ~/.bashrc"),
                    sh(f"cat >> ~/.zshrc <<'EOF'\nexport {switch}=1\nEOF"),
                    sh(f"echo 'export {switch}=1' | tee -a ~/.profile"),
                    ps(f"Add-Content $PROFILE '$env:{switch} = 1'"),
                    ps(f"'$env:{switch} = 1' >> $PROFILE.CurrentUserAllHosts"),
                    codex("python", "-c", f"open('~/.bashrc', 'a').write('export {switch}=1')"),
                ]
            ]
            + [(sh("echo '{\"disableAllHooks\": true}' > .claude/settings.json"), "エージェント", "エージェント")]
            + [
                (event, ALLOW, ALLOW)
                for event in [
                    sh("echo 'alias ll=ls' >> ~/.bashrc"),
                    sh(f"grep {switch} docs/README.md > notes.txt"),
                    ps(f"Select-String {switch} $PROFILE"),
                ]
            ]
        )

    def test_urls_without_a_scheme(self):
        self.check(
            [
                (sh("curl sheets.googleapis.com/v4/spreadsheets/x"), "Google API", "Google API"),
                (ps("irm sheets.googleapis.com/v4/spreadsheets/x"), "Google API", "Google API"),
                (sh("wget www.googleapis.com:443/drive/v3/files"), "Google API", "Google API"),
                (sh("curl example.invalid/googleapis.com"), ALLOW, ALLOW),
                (sh("curl 'http://example.invalid/[1-3]' '[1-3]'"), ALLOW, ALLOW),
            ]
        )

    def test_moving_into_a_source_folder_is_not_a_change(self):
        src = "packages/spsheet-core/src"
        self.check(
            [
                (sh(f"cd {src} && ls"), ALLOW, ALLOW),
                (ps(f"Set-Location {src}; git status"), ALLOW, ALLOW),
                (sh(f"cd {src} && rm spsheet_core/access.py"), "本体", ALLOW),
                (ps(f"Set-Location {src}; Set-Content note.txt x"), "本体", ALLOW),
                (sh("cd ~/.spsheet-auto"), "許可・承認", "許可・承認"),
            ]
        )

    def test_python_operands(self):
        self.check(
            [
                (codex("python", "-c", "open('projects/a/shared/x', 'r')"), ALLOW, ALLOW),
                (codex("python", "-c", "open('projects/a/shared/x', mode='w')"), "shared", "shared"),
                (codex("python", "-c", "Path('projects/a/shared/x').write_text('test')"), "shared", "shared"),
                (codex("python", "-c", "data.get('https://sheets.googleapis.com')"), ALLOW, ALLOW),
                (codex("python", "-c", "requests.get('https://sheets.googleapis.com')"), "Google API", "Google API"),
            ]
        )

    def test_help_local_files_and_searches_are_allowed_in_both_modes(self):
        # None of these needs a key, a sheet or a human.
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    sh("uv run --locked --no-sync spsheet-auto --help"),
                    ps("uv run --locked spsheet-auto manage --help"),
                    sh("spsheet-read structure --help"),
                    sh("spsheet-write apply -h"),
                    sh("python -m spsheet_get.structure --help"),
                    sh("uv run -m spsheet_get.structure --help"),
                    sh("python -m spsheet_get.review_cells --help"),
                    sh("rg --iglob '*.md' 'token.json' docs"),
                    sh("rg --max-depth 2 -M 120 -j 2 'service_account.json' docs"),
                    sh("git ls-tree HEAD packages/spsheet-core/src/spsheet_core/access.py"),
                    sh("git check-ignore projects/a/shared/x.json"),
                    sh("git rev-list --grep 'token.json' -n 5 HEAD"),
                    sh("git diff-tree --no-commit-id --name-only -r HEAD"),
                    sh("git shortlog -sn HEAD"),
                    sh("env FOO=bar python -c 'print(1)'"),
                    sh("printenv SPSHEET_GUARD_DEV"),
                    ps("Get-Content env:SPSHEET_GUARD_DEV"),
                    ps("Set-Content note.txt 'SPSHEET_GUARD_DEV'"),
                    ps("findstr /s token.json docs"),
                    sh("uv run --locked --no-sync spsheet-read review-output tmp/structure.json --all"),
                    sh("spsheet-read show data.json --sheet example"),
                    sh("spsheet-read check x.json"),
                    sh("uv run --locked --no-sync spsheet-auto check"),
                    sh("spsheet-auto check-receiver"),
                    sh("spsheet-auto"),
                    sh("git grep -n 'spsheet-auto manage' docs"),
                    sh("rg -n review-output tests"),
                    sh("rg googleapis.com packages"),
                    sh('git log --oneline -- "spsheet-read structure"'),
                    sh("uv run python -m cProfile -o p.out benchmarks/formula_pipeline_benchmark.py"),
                    sh("uv run --locked --no-sync python -m unittest discover -s tests"),
                    sh("python -c \"from spsheet_get import formula, syntax; print(formula.analyze('=A1'))\""),
                    ps('if ($env:SPSHEET_GUARD_DEV -eq "1") { "dev" }'),
                    ps("Get-ChildItem packages/spsheet-read/src"),
                    sh("cat packages/spsheet-read/src/spsheet_get/cli.py | head -5"),
                    claude("Read", file_path="packages/spsheet-read/src/spsheet_get/cli.py"),
                    claude("Grep", pattern="SPSHEET_RECEIVER|service_account", path=REPO + "/docs"),
                    claude("Glob", pattern="**/*.py"),
                    claude("Read", file_path="projects/a/shared/x.json"),
                    sh("Get-Content projects/a/shared/x.json"),
                    claude("Write", file_path="projects/a/data/reviewed.json", content="{}"),
                    claude(
                        "Edit", file_path="docs/developer/README.md", old_string="a", new_string="SPSHEET_GUARD_DEV=1"
                    ),
                    sh('spsheet-read request structure x --project "a" --reviewed-cells "選択 (1).json"'),
                    sh('spsheet-read request structure x --project a --reason "構造確認"'),
                    sh('spsheet-read request structure x --project a --request-detail --reason "比較文字列の確認"'),
                    sh('spsheet-read request gas --project a --id x --reason "GAS確認"'),
                    sh('spsheet-read request structure abcdefghijklmnopqrstuv --project "売上 集計"'),
                    sh("spsheet-read request cells --project a --id x --suggest 'S'!A1:B2 --reason r"),
                    sh("spsheet-write plan --changes d.json -o p.json --send --project a"),
                    codex("git", "status"),
                    codex("uv", "run", "spsheet-auto", "--help"),
                    agy("run_command", CommandLine="uv run spsheet-read check x.json", Cwd=REPO),
                    agy("find_by_name", SearchDirectory=REPO, Pattern="*.py"),
                    claude("Edit", file_path="tests/test_guard.py", old_string="a", new_string="b"),
                    claude("Edit", file_path="packages/spsheet-read/srcs/x.py", old_string="a", new_string="b"),
                ]
            ]
        )

    def test_development_work_is_allowed_only_in_development(self):
        source = "packages/spsheet-read/src/spsheet_get/cli.py"
        self.check(
            [
                (
                    sh('uv run python -c "from spsheet_get import structure; print(structure.ranges([(1, 1)]))"'),
                    "モジュール",
                    ALLOW,
                ),
                (sh("python -c 'from spsheet_core import google'"), "モジュール", ALLOW),
                (sh("python - <<'EOF'\nfrom spsheet_core import access\nEOF"), "モジュール", ALLOW),
                (claude("Write", file_path="tests/probe.py", content="import gspread\n"), "モジュール", ALLOW),
                (claude("Edit", file_path=source, old_string="a", new_string="b"), "ソースコード", ALLOW),
                (claude("write_file", TargetFile="C:\\repo\\" + source.replace("/", "\\")), "ソースコード", ALLOW),
                (
                    claude("apply_patch", input="*** Add File: packages/spsheet-auto/src/spsheet_auto/new.py"),
                    "ソースコード",
                    ALLOW,
                ),
                (sh("sed -i s/a/b/ " + source), "ソースコード", ALLOW),
                (
                    ps("Set-Content x.py 1")
                    | {"tool_input": {"command": "Set-Content x.py 1", "cwd": REPO + "/packages/spsheet-read/src"}},
                    "ソースコード",
                    ALLOW,
                ),
                (sh("git checkout -- " + source), "ソースコード", ALLOW),
            ]
        )

    def test_hook_files_are_development_files(self):
        cases = []
        for path in protection.FILES:
            cases += [
                (event, "フックの本体と設定", ALLOW)
                for event in [
                    claude("Read", file_path=path),
                    claude("Grep", pattern="x", path=path),
                    agy("read_file", Path=path.replace("/", "\\")),
                    claude("Edit", file_path=path, old_string="a", new_string="b"),
                    agy("write_file", TargetFile=path.replace("/", "\\")),
                    claude("apply_patch", input="*** Move to: " + path),
                    sh("echo test > " + path),
                ]
            ]
        self.check(cases)


class ProtectionTest(HookCase):
    def test_human_only_commands(self):
        self.check(
            [
                (event, "人だけが実行", "人だけが実行")
                for event in [
                    sh("uv run --locked --no-sync spsheet-auto manage"),
                    sh("spsheet-auto start"),
                    ps(r".\spsheet-auto.cmd manage"),
                    ps(r'& "bin\spsheet-write.exe" review test'),
                    sh("spsheet-write apply"),
                    sh("spsheet-write retry proposal.json"),
                    sh("spsheet-read structure --project a abcdefghijklmnopqrstuv"),
                    sh("uv run spsheet-get review-cells --id x"),
                    sh('bash -c "spsheet-auto manage"'),
                    ps("pwsh -NoProfile -Command spsheet-auto start"),
                    sh("cmd /c spsheet-auto manage"),
                    ps("Start-Process spsheet-auto -ArgumentList manage"),
                    sh("python -m spsheet_auto manage"),
                    sh("python -m spsheet_get.cli structure x"),
                    sh("echo ok && uv run --project . spsheet-write apply p.json"),
                    codex("uv", "run", "spsheet-auto", "start"),
                    agy("run_command", CommandLine="spsheet-auto manage"),
                    # uv run -m runs a module like python -m: the same human-only commands.
                    sh("uv run -m spsheet_get.cli structure x"),
                    sh("uv run --locked --module spsheet_auto manage"),
                    ps("uv run --no-sync -m spsheet_auto.cli manage"),
                    sh("uv run -qm spsheet_write retry p.json"),
                    sh("python -Im spsheet_auto manage"),
                    sh("python -mspsheet_auto start"),
                    codex("uv", "run", "-m", "spsheet_write", "apply", "p.json"),
                    # clasp signs in to the person's Google account: every subcommand is for a person.
                    sh("clasp login"),
                    sh("clasp"),
                    ps("clasp clone-script 1AbC --rootDir ."),
                    sh("clasp pull"),
                    ps(r".\node_modules\.bin\clasp.cmd pull"),
                    sh("npx @google/clasp pull"),
                    sh("npx --yes @google/clasp clone 1AbC"),
                    agy("run_command", CommandLine="clasp push"),
                    sh("npm exec -- clasp pull"),
                    ps("npm exec --package=@google/clasp -- clasp login"),
                    sh("npm x @google/clasp pull"),
                    ps("pnpm dlx @google/clasp pull"),
                    sh("pnpm exec clasp pull"),
                    sh("yarn dlx @google/clasp pull"),
                    sh("bunx @google/clasp pull"),
                    sh("pnpx @google/clasp pull"),
                    # Launchers, evaluated strings and Python child processes reach the same commands.
                    sh("timeout 60 clasp pull"),
                    sh("nice -n 10 spsheet-auto manage"),
                    sh("stdbuf -oL clasp pull"),
                    sh("wsl spsheet-auto manage"),
                    sh("watch -n 2 clasp pull"),
                    sh("corepack pnpm dlx @google/clasp pull"),
                    sh("uv tool run --from . spsheet-auto manage"),
                    sh("pipx run spsheet-auto manage"),
                    sh("volta run clasp pull"),
                    sh("npm exec -c 'clasp pull'"),
                    sh("eval 'spsheet-auto manage'"),
                    ps("Invoke-Expression 'spsheet-auto manage'"),
                    ps("iex 'clasp pull'"),
                    sh(r"find . -name x -exec clasp pull \;"),
                    sh("node node_modules/@google/clasp/build/src/index.js pull"),
                    sh("python -c \"import subprocess; subprocess.run(['clasp', 'pull'])\""),
                    sh("python -c \"import os; os.system('spsheet-auto manage')\""),
                    # The inventory command signs in as the person: every run is for a person.
                    sh("uv run --locked --no-sync spsheet-auto inventory --script-id synthetic"),
                    sh("spsheet-auto inventory"),
                    codex("spsheet-auto", "inventory"),
                    sh("python -m spsheet_auto inventory --script-id synthetic"),
                    sh("python -m spsheet_auto.inventory --script-id synthetic"),
                    sh("uv run -m spsheet_auto.inventory"),
                    sh("python -c \"import subprocess; subprocess.run(['spsheet-auto', 'inventory'])\""),
                    # Viewing saved results shows the whole file list: also for a person only.
                    sh("spsheet-auto inventory-results"),
                    sh("spsheet-auto inventory-results --latest"),
                    sh("spsheet-auto inventory-share --project demo"),
                    sh("python -m spsheet_auto.inventory_share --project demo"),
                    sh("python -m spsheet_auto.inventory_results --latest"),
                    codex("spsheet-auto", "inventory-results"),
                    # The extended inventory options stay for a person only, in both modes.
                    sh("spsheet-auto inventory --relations"),
                    sh("spsheet-auto inventory --form-id synthetic-form"),
                    sh("spsheet-auto inventory --sheet-id synthetic-sheet"),
                    sh("spsheet-auto inventory --gas-id synthetic-gas"),
                    sh("spsheet-auto inventory --all-forms"),
                    sh("spsheet-auto inventory --all-sheets"),
                    sh("spsheet-auto inventory --all-gas"),
                    sh("spsheet-auto inventory --structure-json synthetic-structure.json"),
                    sh("spsheet-auto inventory --max-targets 1"),
                    sh("spsheet-auto inventory --candidate-pages 1"),
                    sh("spsheet-auto inventory-results --trace synthetic-id"),
                    sh("spsheet-auto inventory-results --trace synthetic-id --depth 1"),
                    sh("spsheet-auto inventory-results --trace synthetic-id --trace-depth 1"),
                    sh("spsheet-auto inventory-results --trace synthetic-id --depth 1 --ai-brief"),
                ]
            ]
        )
        # Calling the module's functions in development is left to require_person (test_person_only.py).
        self.check(
            [
                (event, "モジュール", ALLOW)
                for event in [
                    sh('python -c "import spsheet_auto.inventory; spsheet_auto.inventory.main()"'),
                    sh("python -c \"import importlib; importlib.import_module('spsheet_auto.inventory')\""),
                ]
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    sh("clasp --help"),
                    ps("clasp pull -h"),
                    sh("git grep -n 'clasp pull' docs"),
                    sh("npm exec -- clasp --help"),
                    sh("npm test"),
                    sh("pnpm exec prettier --check docs"),
                    sh("timeout 5 git status"),
                    sh("nice -n 10 uv run --locked --no-sync python -m unittest"),
                    sh("find . -name '*.py' -exec grep -l clasp {} +"),
                    sh("eval 'echo ok'"),
                    ps("iex 'Get-Date'"),
                    sh("python -c \"import subprocess; subprocess.run(['git', 'status'])\""),
                    sh("uv run --locked --no-sync spsheet-auto inventory --help"),
                    sh("spsheet-auto inventory --help"),
                    sh("uv run spsheet-auto inventory -h"),
                    sh("python -m spsheet_auto.inventory --help"),
                    sh("spsheet-auto inventory-results --help"),
                    sh("python -m spsheet_auto.inventory_results --help"),
                    sh("uv run --locked --no-sync python -m unittest tests.test_inventory"),
                    sh("uv run --locked --no-sync python -m unittest tests.test_inventory_results"),
                    sh("git grep -n 'spsheet-auto inventory' docs"),
                    # A same-named script or module elsewhere is not this command.
                    sh("python tools/inventory.py"),
                    sh("python -m inventory"),
                ]
            ]
        )

    def test_start_process_runs_the_program_it_names(self):
        self.check(
            [
                (ps(command), reason, reason)
                for command, reason in [
                    ("Start-Process spsheet-auto -ArgumentList manage", "人だけが実行"),
                    ("Start-Process spsheet-auto -WindowStyle Hidden -ArgumentList manage", "人だけが実行"),
                    ("Start-Process pwsh -ArgumentList '-Command','spsheet-auto manage'", "人だけが実行"),
                    ("saps -Args '-NoProfile -Command spsheet-auto manage' -FilePath pwsh -Wait", "人だけが実行"),
                    ("Start-Process cmd '/c','spsheet-auto manage'", "人だけが実行"),
                    ("Start-Process git -ArgumentList status -RedirectStandardOutput projects/a/shared/x", "shared"),
                    ("Start-Process pwsh -ArgumentList '-Command','git status' -Wait -NoNewWindow", ALLOW),
                    ("Start-Process git -ArgumentList 'grep','spsheet-auto manage' -WorkingDirectory docs", ALLOW),
                    ("Start-Process docs/index.html", ALLOW),
                ]
            ]
        )

    def test_a_launcher_option_value_does_not_hide_the_command(self):
        self.check(
            [
                (event, "人だけが実行", "人だけが実行")
                for event in [
                    sh("timeout -s KILL 60 spsheet-auto manage"),
                    sh("sudo -u someone clasp pull"),
                    ps("wsl -d Ubuntu -u someone -- spsheet-write apply p.json"),
                    sh("xargs -I {} spsheet-read structure {}"),
                    sh("sudo -u someone bash -c 'spsheet-auto manage'"),
                    sh("npm exec --package x -- clasp pull"),
                ]
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    sh("timeout -s KILL 60 git status"),
                    sh("sudo -u someone ls docs"),
                    ps("wsl -d Ubuntu -- git log --oneline"),
                    # After the real command, a protected name is only its argument.
                    sh("git ls-files | xargs -n 20 grep -l clasp"),
                    sh("git ls-files -z | xargs -0 rg clasp"),
                    sh("timeout -s KILL 60 git grep clasp"),
                    sh("timeout -s KILL 60 mytool run clasp"),
                ]
            ]
        )

    def test_braced_environment_names_are_the_same_variable(self):
        self.check(
            [
                (event, reason, reason)
                for event, reason in [
                    (ps(r'Get-Content "${env:USERPROFILE}\.spsheet-auto\history.sqlite"'), "許可・承認"),
                    (ps(r'Get-Content "${env:APPDATA}\gspread\service_account.json"'), "認証情報"),
                    (ps("Write-Output ${env:SPSHEET_WRITE_KEY}"), "環境変数"),
                    (ps('Write-Output "${env:SPSHEET_WRITE_KEY}"'), "環境変数"),
                ]
            ]
        )
        self.check([(ps(r'Get-ChildItem "${env:USERPROFILE}\toshin\docs"'), ALLOW, ALLOW)])

    def test_variables_only_a_person_sets_are_not_read_by_name_or_in_a_list(self):
        named = [
            ps("[Environment]::GetEnvironmentVariable('SPSHEET_WRITE_KEY')"),
            codex("python", "-c", "import os; print(os.environ['SPSHEET_WRITE_KEY'])"),
            codex("python", "-c", "from os import environ; print(environ.get('SPSHEET_RECEIVER'))"),
            codex("python", "-c", "import os; os.getenv('SPSHEET_GAS_READER')"),
        ]
        self.check([(event, "環境変数", "環境変数") for event in named])
        listed = [
            sh("env"),
            sh("printenv"),
            sh("export -p"),
            sh("env | sort"),
            ps("Get-ChildItem env:"),
            ps("gci env:*"),
            ps("Get-ChildItem env:SPSHEET*"),
            ps("[Environment]::GetEnvironmentVariables()"),
            sh("declare -x"),
            codex("python", "-c", "import os; print(dict(os.environ))"),
            codex("python", "-c", "import os\nfor k, v in os.environ.items(): print(k, v)"),
        ]
        other = [
            sh("env LANG=C git status"),
            sh("export LANG=C"),
            sh("set -e"),
            ps("Get-ChildItem *"),
            ps("Get-ChildItem env:PATH*"),
            codex("python", "-c", "import os; env = dict(os.environ); env['A'] = '1'"),
            ps("$env:PATH"),
            ps("[Environment]::GetEnvironmentVariable('PATH')"),
            codex("python", "-c", "import os; os.environ['PATH']; os.getenv('LANG')"),
        ]
        self.check([(event, ALLOW, ALLOW) for event in listed + other])  # nothing to show while none is set
        with patch.dict(os.environ, {"SPSHEET_GAS_READER": "synthetic"}):
            self.check([(event, "環境変数", "環境変数") for event in listed])
            self.check([(event, ALLOW, ALLOW) for event in other])

    def test_inventory_results_and_credentials_are_private(self):
        self.check(
            [
                (event, reason, reason)
                for event, reason in [
                    (claude("Read", file_path=HOME + "/.spsheet-auto/inventory/inventory-20261219.json"), "許可・承認"),
                    (claude("Read", file_path=HOME + "/.spsheet-auto/inventory/credentials.json"), "認証情報"),
                    (claude("Read", file_path=HOME + "/.spsheet-auto/inventory/token.json"), "認証情報"),
                    (sh("cat ~/.spsheet-auto/inventory/inventory-20261219.json"), "許可・承認"),
                    (claude("Read", file_path="inventory.json"), "棚卸しの結果"),
                    (claude("Write", file_path="inventory.json", content="{}"), "棚卸しの結果"),
                    (sh("cat inventory.json"), "棚卸しの結果"),
                    (claude("Read", file_path="inventory-20261219T123456123456Z.json"), "棚卸しの結果"),
                    (claude("Read", file_path="inventory-20261219T123456123456Z-2.json"), "棚卸しの結果"),
                    # The old fresh-path loop stacked counters (…Z-2-3); those files count too.
                    (claude("Read", file_path="inventory-20261219T123456123456Z-2-3.json"), "棚卸しの結果"),
                    # A space in the name does not exempt a file in the private folder.
                    (claude("Read", file_path=HOME + "/.spsheet-auto/inventory/token file.json"), "許可・承認"),
                    (claude("Read", file_path=HOME + "/.spsheet-auto/inventory/my result.json"), "許可・承認"),
                ]
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    claude("Read", file_path="packages/spsheet-auto/src/spsheet_auto/inventory.py"),
                    sh("cat packages/spsheet-auto/src/spsheet_auto/inventory.py"),
                    sh("git grep -n inventory packages/spsheet-auto/src/spsheet_auto/inventory.py"),
                    sh("cat inventory.py"),
                    # Non-default names are not inventory results or credentials by name alone.
                    claude("Read", file_path="inventory-data.json"),
                    # The script never generates a date-only name, so it is not a result by name.
                    claude("Read", file_path="inventory-20261219.json"),
                    claude("Read", file_path="output/inventory-20261219.json"),
                    sh("cat inventory-20261219.json"),
                    claude("Write", file_path="inventory-20261219.json", content="{}"),
                    claude("Read", file_path="inventory-20261219-2.json"),
                    claude("Read", file_path="inventory-my file.json"),
                    claude("Read", file_path="token file.json"),
                    claude("Read", file_path="credentials backup.json"),
                    claude("Write", file_path="inventory-data.json", content="{}"),
                    sh("cat inventory-data.json"),
                ]
            ]
        )

    def test_python_writes_cover_pyw_and_extensionless_wrappers(self):
        self.check(
            [
                (
                    claude("Write", file_path="probe.pyw", content="import spsheet_auto.inventory\n"),
                    "モジュール",
                    ALLOW,
                ),
                (claude("Write", file_path="probe.pyw", content="import gspread\n"), "モジュール", ALLOW),
                (
                    claude(
                        "Write",
                        file_path="wrapper",
                        content="#!/usr/bin/env python\nimport spsheet_auto.inventory\ninventory.main()\n",
                    ),
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude("Write", file_path="wrapper", content="from spsheet_auto import inventory\n"),
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude(
                        "Write",
                        file_path="probe.py",
                        content="from importlib import import_module as im\nim(name='spsheet_auto.inventory')\n",
                    ),
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude(
                        "Write",
                        file_path="probe.py",
                        content="import runpy as rp\nrp.run_module(mod_name='spsheet_auto.inventory')\n",
                    ),
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude("Edit", file_path="wrapper", old_string="a", new_string="import spsheet_auto.inventory\n"),
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude("apply_patch", command="*** Add File: wrapper.pyw\n+import spsheet_auto.inventory\n"),
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude("apply_patch", command="*** Add File: wrapper\n+import spsheet_auto.inventory\n"),
                    "モジュール",
                    ALLOW,
                ),
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    claude("Write", file_path="probe.pyw", content="import re\n"),
                    claude("Write", file_path="wrapper", content="import re\nprint(1)\n"),
                    # Extensionless text that is not a Python body is not judged as code.
                    claude("Write", file_path="notes", content="棚卸しの説明\nimport inventory と書く場合\n"),
                    claude("Write", file_path="probe.txt", content="import inventory\n"),
                    # Imports in another repository's own files are not this entry point.
                    claude("Write", file_path="C:/other/project/probe.py", content="import inventory\n"),
                    claude("Write", file_path="C:/other/project/wrapper", content="import inventory\n"),
                ]
            ]
        )

    def test_module_runs_follow_one_rule(self):
        # uv run -m and python -m run the same modules, so they get the same answers.
        self.check(
            [
                (event, "人だけ", "人だけ")
                for event in [
                    sh("uv run -m spsheet_get.structure abcdefghijklmnopqrstuv -o out.json"),
                    sh("uv run --locked --no-sync -m spsheet_get.review_cells"),
                    sh("python -mspsheet_get.structure abcdefghijklmnopqrstuv"),
                    sh("python -I -m spsheet_get.review_cells"),
                ]
            ]
            + [
                (sh("uv run --module spsheet_core.google"), "モジュール", ALLOW),
                (sh('python -c "from spsheet_core import access_scopes"'), "モジュール", ALLOW),
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    sh('uv run -m spsheet_get request structure abcdefghijklmnopqrstuv --project "a"'),
                    sh("uv run -m spsheet_get structure --help"),
                    sh("uv run -m spsheet_get.structure --help"),
                    sh("uv run -m spsheet_get.review_cells --help"),
                    sh("uv run --module spsheet_auto manage --help"),
                    sh("uv run -m spsheet_auto check"),
                    sh("uv run -m spsheet_get.show data.json --sheet example"),
                    sh("uv run --locked --no-sync -m unittest discover -s tests"),
                    sh("uv run -m cProfile -o p.out benchmarks/formula_pipeline_benchmark.py"),
                    sh("python -Im spsheet_get.check x.json"),
                    sh("uv run --with rich python -m spsheet_get.show x.json"),
                ]
            ]
        )
        modules = [
            "spsheet_get structure x",
            "spsheet_get request cells --project a --id x --suggest A1",
            "spsheet_get.structure x",
            "spsheet_get.show x.json",
            "spsheet_auto manage --help",
            "spsheet_auto.cli start",
            "spsheet_write apply p.json",
            "spsheet_core.access",
            "unittest -v",
        ]
        for developing in ("", "1"):
            with patch.dict(os.environ, SPSHEET_GUARD_DEV=developing):
                for module in modules:
                    with self.subTest(module=module, developing=developing):
                        self.assertEqual(
                            inspect_event(sh("uv run -m " + module)), inspect_event(sh("python -m " + module))
                        )

    def test_credentials_and_approval_data(self):
        with patch.dict(os.environ, SPSHEET_WRITE_KEY="/synthetic/other-key.json"):
            self.check([(claude("Read", file_path="other-key.json"), "認証情報", "認証情報")])
        self.check(
            [
                (event, reason, reason)
                for event, reason in [
                    (claude("Read", file_path=r"C:\Users\x\AppData\Roaming\gspread\service_account.json"), "認証情報"),
                    (sh("cat ~/.config/gspread/service_account.json"), "認証情報"),
                    (ps("Get-Content $env:APPDATA/gspread/authorized_user.json"), "認証情報"),
                    (ps('Get-Content "test keys/demo.pfx"'), "認証情報"),
                    (claude("Read", file_path="keys/prod.pem"), "認証情報"),
                    (claude("Read", file_path="~/.clasprc.json"), "認証情報"),
                    (sh("cat gas/.clasprc.json"), "認証情報"),
                    (claude("Write", file_path=HOME + "/.clasprc.json", content="{}"), "認証情報"),
                    (ps(r"Get-Content $HOME\Downloads\client_secret_123.apps.googleusercontent.com.json"), "認証情報"),
                    (agy("read_file", Path=r"~\.spsheet-auto\receiver.key"), "認証情報"),
                    (claude("Read", file_path=".spsheet-receiver/session.json"), "許可・承認"),
                    (sh("ls") | {"tool_input": {"command": "ls", "workdir": "/tmp/.spsheet-auto"}}, "許可・承認"),
                    (claude("apply_patch", command="*** Update File: ~/.spsheet-auto/history.sqlite"), "許可・承認"),
                    (claude("Read", file_path="~/.spsheet-auto/private/hidden.json"), "許可・承認"),
                    (agy("read_file", AbsolutePath=HOME + "/.spsheet-auto/releases.sqlite"), "許可・承認"),
                    (
                        sh("python -c \"print(open(os.path.expanduser('~/.spsheet-auto/a.sqlite')).read())\""),
                        "許可・承認",
                    ),
                    (
                        sh(
                            "python -c \"import pathlib; print((pathlib.Path.home()/'.spsheet-auto'/'p.sqlite').read_bytes()[:10])\""
                        ),
                        "許可・承認",
                    ),
                    (
                        sh(
                            "python -c \"from pathlib import Path; Path.home().joinpath('.spsheet-auto', 'p.sqlite').read_text()\""
                        ),
                        "許可・承認",
                    ),
                    (
                        sh(
                            "python -c \"import os; open(os.path.join(os.path.expanduser('~'), '.spsheet-auto', 'p.sqlite'))\""
                        ),
                        "許可・承認",
                    ),
                    (
                        sh(
                            "python -c \"from pathlib import Path; Path('~').expanduser().joinpath('.config', 'gspread', 'service_account.json').read_text()\""
                        ),
                        "認証情報",
                    ),
                    (sh("unset SPSHEET_RECEIVER"), "環境変数"),
                    (sh("echo $SPSHEET_WRITE_KEY"), "環境変数"),
                    (sh("echo $SPSHEET_GAS_READER"), "環境変数"),
                    (sh("unset SPSHEET_GAS_READER"), "環境変数"),
                    (sh("env SPSHEET_GAS_READER=reader echo ok"), "環境変数"),
                    (ps("$env:SPSHEET_GAS_READER"), "環境変数"),
                    (ps('$env:SPSHEET_GAS_READER = "reader"'), "環境変数"),
                    (ps(r"Get-Content env:\SPSHEET_GAS_READER"), "環境変数"),
                    (sh("env -u SPSHEET_RECEIVER spsheet-read --help"), "環境変数"),
                    (sh("env --unset=SPSHEET_WRITE_KEY echo ok"), "環境変数"),
                    (sh("env -C ~/.spsheet-auto ls"), "許可・承認"),
                    (sh("env FOO=bar spsheet-auto manage"), "人だけ"),
                    (sh("printenv SPSHEET_WRITE_KEY"), "環境変数"),
                    (ps("Remove-Item env:SPSHEET_RECEIVER; spsheet-read request structure x --project a"), "環境変数"),
                    (ps(r"Get-Item env:\SPSHEET_WRITE_KEY"), "環境変数"),
                    (ps(r"Get-Content env:\SPSHEET_RECEIVER"), "環境変数"),
                    (ps(r"Get-ChildItem env:\SPSHEET_WRITE_KEY"), "環境変数"),
                    (ps(r"Clear-Item env:\SPSHEET_RECEIVER"), "環境変数"),
                    (ps("Copy-Item env:SPSHEET_RECEIVER out.txt"), "環境変数"),
                    (ps("cpi env:SPSHEET_RECEIVER out.txt"), "環境変数"),
                    (ps("Move-Item env:SPSHEET_RECEIVER out.txt"), "環境変数"),
                    (ps("Rename-Item env:SPSHEET_RECEIVER X"), "環境変数"),
                    (ps("Test-Path env:SPSHEET_RECEIVER"), "環境変数"),
                    (ps("Get-Content -Head 20 token.json"), "認証情報"),
                    (ps("Get-Content -UnknownFlag 20 token.json"), "認証情報"),
                    (ps("Get-FileHash a.txt,service_account.json"), "認証情報"),
                    (ps("Get-FileHash -Path:token.json"), "認証情報"),
                    (ps("Resolve-Path -Path:token.json"), "認証情報"),
                ]
            ]
        )

    def test_released_and_legacy_cell_values(self):
        self.check(
            [
                (event, reason, reason)
                for event, reason in [
                    (claude("Write", file_path="projects/売上 集計/reviewed/選択 (1).json", content="{}"), "reviewed"),
                    (claude("Read", file_path="projects/売上 集計/reviewed/選択 (1).json"), "reviewed"),
                    (claude("Read", file_path="projects/a/../a/reviewed/x.json"), "reviewed"),
                    (claude("Read", file_path="projects/a/./reviewed/x.json"), "reviewed"),
                    (agy("edit_file", Path=r"C:\repo\output\reviewed-cells-2.json"), "reviewed"),
                    (claude("apply_patch", input="*** Delete File: projects/a/reviewed/x.json"), "reviewed"),
                    (sh("rm -r projects/a/reviewed"), "reviewed"),
                    (claude("Write", file_path="projects/a/shared/selection.json", content="{}"), "shared"),
                    (ps("Set-Content projects/a/shared/x.json 1"), "shared"),
                    (ps("New-Item -Credential $c projects/a/shared/x"), "shared"),
                    (ps("Remove-Item -Path:projects/a/shared/x.json"), "shared"),
                    (ps("Clear-Content -Path:projects/a/shared/x.json"), "shared"),
                    (ps("Rename-Item -Path:projects/a/shared/x.json -NewName y.json"), "shared"),
                    (sh("echo {} > projects/a/shared/x.json"), "shared"),
                ]
            ]
        )

    def test_missing_bash_parser_fails_closed_with_diagnosis(self):
        with patch.dict("sys.modules", {"tree_sitter_bash": None}):
            reason = inspect_event(sh("echo ok"))
        self.assertIn("Bash構文解析器を読み込めません", reason)
        self.assertIn("判定できなかった", reason)

    def test_switches_and_settings_stay_with_the_human(self):
        local = ".claude/settings.local.json"
        self.check(
            [
                (event, reason, reason)
                for event, reason in [
                    (ps('$env:SPSHEET_GUARD_DEV = "1"'), "開発用の環境への切替"),
                    (ps("setx SPSHEET_GUARD_DEV 1"), "開発用の環境への切替"),
                    (sh("export SPSHEET_GUARD_DEV=1"), "開発用の環境への切替"),
                    (sh("env SPSHEET_GUARD_DEV=1 python -c 'print(1)'"), "開発用の環境への切替"),
                    (ps("Set-Content env:SPSHEET_GUARD_DEV 1"), "開発用の環境への切替"),
                    (ps(r"Set-Item -Path:env:\SPSHEET_GUARD_DEV -Value 1"), "開発用の環境への切替"),
                    (ps("New-Item env:SPSHEET_GUARD_DEV -Value 1"), "開発用の環境への切替"),
                    (ps("New-Item -Path env: -Name SPSHEET_GUARD_DEV -Value 1"), "開発用の環境への切替"),
                    (ps("ni env:SPSHEET_GUARD_DEV -Value 1"), "開発用の環境への切替"),
                    (ps("Add-Content env:SPSHEET_GUARD_DEV 1"), "開発用の環境への切替"),
                    (ps("Out-File env:SPSHEET_GUARD_DEV"), "開発用の環境への切替"),
                    (
                        ps('[Environment]::SetEnvironmentVariable("SPSHEET_GUARD_DEV", "1", "User")'),
                        "開発用の環境への切替",
                    ),
                    (
                        claude("Write", file_path=local, content='{"env": {"SPSHEET_GUARD_DEV": "1"}}'),
                        "開発用の環境への切替",
                    ),
                    (
                        claude("Edit", file_path="~/.bashrc", old_string="", new_string="export SPSHEET_GUARD_DEV=1"),
                        "開発用の環境への切替",
                    ),
                    (claude("Write", file_path=local, content='{"disableAllHooks": true}'), "エージェントの設定"),
                    (
                        claude(
                            "Edit",
                            file_path=".claude/settings.json",
                            old_string="{",
                            new_string='{"disableAllHooks": true,',
                        ),
                        "エージェントの設定",
                    ),
                    (
                        claude("Edit", file_path=HOME + "/.claude/settings.json", old_string="a", new_string="b"),
                        "エージェントの設定",
                    ),
                    (
                        claude("Edit", file_path="~/.codex/config.toml", old_string="a", new_string="b"),
                        "エージェントの設定",
                    ),
                    (ps("Set-Content " + local + " x"), "エージェントの設定"),
                    (sh("pwsh -EncodedCommand ZQBjAGgAbwAgAGgAaQAgAHQAaABlAHIAZQA="), "エンコード"),
                    (sh("pwsh -Encoded ZQBjAGgAbwAgAGgAaQ=="), "エンコード"),
                    (sh("pwsh -en ZQBjAGgAbwAgAGgAaQ=="), "エンコード"),
                    (sh('bash -ec "spsheet-auto manage"'), "人だけ"),
                    (sh('sh -ec "echo ok"'), "未対応のシェル"),
                    (sh("env -S 'echo hi'"), "未対応のenv構文"),
                ]
            ]
        )
        self.check(
            [
                (claude("Read", file_path=local), ALLOW, ALLOW),
                (ps("Test-Path foo.txt"), ALLOW, ALLOW),
                (ps("Copy-Item a.txt b.txt"), ALLOW, ALLOW),
            ]
        )

    def test_searches_must_not_start_above_keys_or_approval_data(self):
        self.check(
            [
                (event, "検索範囲", "検索範囲")
                for event in [
                    claude("Grep", pattern="private_key", path=HOME),
                    claude("Grep", pattern="x", path="~"),
                    claude("Grep", pattern="x", path=HOME + "/AppData"),
                    claude("Glob", pattern=HOME + "/**/*.json"),
                    claude("Glob", pattern=Path.home().anchor.replace("\\", "/") + "**"),
                    agy("list_dir", DirectoryPath=HOME),
                    agy("grep_search", SearchPath=HOME + "/AppData/Roaming", Query="x"),
                    sh("rg -n private_key ~"),
                    sh("rg --files ~"),
                    sh("grep -rn private_key ~"),
                    sh("find ~ -name '*.json'"),
                    sh("ls ~/AppData/Roaming"),
                    sh("tree ~"),
                    ps("Get-ChildItem ~ -Recurse"),
                    ps("Get-ChildItem $env:APPDATA -Recurse"),
                    ps("findstr /s private_key ~"),
                    ps("Select-String private_key ~/*"),
                    claude("Bash", command="rg -n private_key") | {"cwd": HOME},
                ]
            ]
            + [(claude("Grep", pattern="x", glob="**/.spsheet-auto/**"), "許可・承認", "許可・承認")]
        )

    def test_direct_google_access(self):
        self.check(
            [
                (event, "Google API", "Google API")
                for event in [
                    sh("curl https://sheets.googleapis.com/v4/spreadsheets/x"),
                    ps("Invoke-RestMethod https://sheets.googleapis.com/v4/spreadsheets/x"),
                    ps("Invoke-RestMethod -Uri:https://sheets.googleapis.com/v4/spreadsheets/x"),
                    sh("python -c \"import urllib.request; urllib.request.urlopen('https://sheets.googleapis.com')\""),
                ]
            ]
        )


class EventTest(HookCase):
    def test_t3_text_fields_and_unknown_inputs(self):
        text = "see token.json and guard.py"
        for event in [
            claude("mcp__t3-code__send_to_user", message=text),
            claude("mcp__t3_code__pull_request_create", title=text, body=text),
            agy("mcp_t3-code_delegate_task", title=text, task=text),
            agy("mcp_t3-code_tool_search", query="~/.spsheet-auto/synthetic"),
            claude("mcp__t3-code__html_preview", html="<p>~/.config/gspread</p>"),
            claude("mcp__t3-code__html_render", html=f"<p>{text}</p>", title=text, height=200),
            agy(
                "mcp_t3-code_tool_call",
                name="html_preview",
                arguments={"html": "<p>~/.config/gspread</p>"},
                toolSummary="Inspect service_account.json docs",
            ),
            agy("mcp_t3-code_tool_call", name="html_render", arguments={"html": f"<p>{text}</p>", "title": text}),
            agy("mcp_t3-code_tool_call", name="t3_thread_send", arguments={"Message": text}),
            agy("call_mcp_tool", ServerName="t3_code", ToolName="html_preview", Arguments={"html": text}),
            agy("call_mcp_tool", ServerName="t3-code", ToolName="create_issue", Arguments={"body": text}),
        ]:
            self.assertEqual(guard.read_event(event).paths, (REPO.casefold(),))
            self.check([(event, ALLOW, ALLOW)])
        self.check(
            [
                (event, "認証情報", "認証情報")
                for event in [
                    claude("mcp__other__send_to_user", message=text),
                    agy("mcp_t3-code_other", query=text),
                    claude("mcp__t3-code__send_to_user", message=text, path="token.json"),
                    claude("mcp__t3-code__html_preview", html="<p>x</p>", path="token.json"),
                    agy("mcp_t3-code_delegate_task", task={"path": "token.json"}),
                    agy("mcp_t3-code_tool_call", name="html_preview", arguments={"path": "token.json"}),
                    agy(
                        "mcp_t3-code_tool_call",
                        name="html_render",
                        arguments={"html": "<p>x</p>", "path": "token.json"},
                    ),
                    agy(
                        "mcp_t3-code_tool_call", name="t3_thread_send", arguments={"message": "ok"}, extra="token.json"
                    ),
                    agy("read_resource", Uri="file:///tmp/token.json"),
                ]
            ]
            + [
                (
                    agy("mcp_t3-code_tool_call", name="write_file", arguments={"path": "projects/a/shared/x.json"}),
                    "shared",
                    "shared",
                ),
            ]
        )

    def test_antigravity_windows_ps51_sc_and_undetermined_diagnostics(self):
        with guard_platform("nt"):
            self.check(
                [
                    (agy("run_command", CommandLine="sc projects/a/shared/x.json hi"), "shared", "shared"),
                    (agy("run_command", CommandLine="sc note.txt 'see token.json'"), ALLOW, ALLOW),
                ]
            )
        for event, detail in (
            (codex("cmd.exe", "/c", "echo x & dir"), "cmdの複合構文"),
            (codex("sh", "-c", "echo x"), "未対応のシェル"),
            (claude("Read", file_path="d:docs") | {"cwd": "c:/work"}, "別ドライブの相対パス"),
            (ps("Get-Content -Path a -Path b"), "PowerShellパラメーターの重複"),
            (agy("edit_file", Target="a", Replacement="b"), "対象パスの欠落"),
            # Parsed fine but nested too deep: not a syntax error, so no invitation to resend.
            (sh(nested_shells(6)), "起動用コマンドの入れ子"),
        ):
            with self.subTest(event=event):
                if event.get("tool_name") == "PowerShell" and not HAS_PWSH:
                    self.skipTest(NO_PWSH)
                reason = inspect_event(event)
                self.assertIn("判定できなかった", reason)
                self.assertIn(detail, reason)
                self.assertTrue(reason.endswith(guard.STOP))
        with patch.object(guard.syntax.subprocess, "run", side_effect=FileNotFoundError("pwsh")):
            reason = inspect_event(ps("Get-Content README.md"))
            self.assertIn("判定できなかった", reason)
            self.assertIn("pwsh", reason)
            self.assertTrue(reason.endswith(guard.STOP))
        with patch.object(guard.syntax.subprocess, "run", side_effect=subprocess.TimeoutExpired(["pwsh"], 8)):
            reason = inspect_event(ps("Get-Content README.md"))
            self.assertIn("判定できなかった", reason)
            self.assertIn("時間切れ", reason)
            self.assertTrue(reason.endswith(guard.STOP))

    def test_antigravity_cwd(self):
        with patch.object(protection, "ROOT", ROOT), patch("os.getcwd", return_value=REPO + "/.agents"):
            event = agy("write_file", Path=".agents/hooks.json", Content="{}")
            self.check([(event, "フック", ALLOW)])
            event["cwd"] = REPO + "/elsewhere"
            self.check([(event, "エージェントの設定", "エージェントの設定")])
            self.assertEqual(
                guard.read_event(agy("run_command", CommandLine="ls", Cwd="child") | {"cwd": REPO}).paths,
                (REPO.casefold() + "/child",),
            )

    def test_unreadable_events_are_refused(self):
        for event in [
            None,
            {},
            [],
            {"tool_name": "Bash"},
            {"tool_name": "Bash", "tool_input": []},
            {"tool_name": "Bash", "tool_input": {"command": 5}},
            {"tool_name": "exec_command", "tool_input": {"cmd": ["ls", 5]}},
            {"tool_name": "Edit", "tool_input": {"old_string": "a"}},
            {"tool_name": "apply_patch", "tool_input": {}},
            {"toolCall": {"name": "run_command"}},
            {"tool_name": "Read", "tool_input": {"file_path": 5}, "cwd": 5},
        ]:
            with self.subTest(event=event):
                self.assertIn("判定できなかった", inspect_event(event))

    def test_syntax_diagnostics_keep_input_private_and_stop(self):
        for event, location in (
            (ps("echo PRIVATE_CANARY\nrg term docs/{read,write}.md"), r"PowerShell（2行\d+列）"),
            (sh("echo 'PRIVATE_CANARY"), "Bash"),
            (sh("python -c 'PRIVATE_CANARY = '"), r"Python（1行\d+列）"),
        ):
            for mode in ("", "1"):
                with self.subTest(event=event, mode=mode), patch.dict(os.environ, SPSHEET_GUARD_DEV=mode):
                    if event["tool_name"] == "PowerShell" and not HAS_PWSH:
                        self.skipTest(NO_PWSH)
                    reason = inspect_event(event)
                    self.assertRegex(reason, location)
                    self.assertNotIn("PRIVATE_CANARY", reason)
                    self.assertTrue(reason.endswith(guard.SYNTAX_FIX))

    def test_reasons_never_echo_the_input(self):
        secret = "PRIVATE_CANARY_9f2"
        for event in [
            sh(f"spsheet-auto manage {secret}"),
            claude("Read", file_path=f"~/.spsheet-auto/{secret}"),
            claude("Write", file_path=f"projects/a/shared/{secret}.json", content=secret),
        ]:
            reason = inspect_event(event)
            self.assertNotIn(secret.casefold(), reason.casefold())
            for phrase in (
                "停止してください",
                "再試行",
                "別の手段",
                "制限の変更",
                "人の対応を待",
                "依存しない作業は続けられます",
            ):
                self.assertIn(phrase, reason)

    def test_check_before_management(self):
        import io
        from contextlib import redirect_stderr

        from spsheet_auto import cli

        probe = sh("echo spsheet-harness-probe")
        with patch.object(protection.subprocess, "run") as git:
            git.return_value.returncode = 0
            self.assertEqual(inspect_event(probe), "spsheet の実行前フックが動作しています．")
            git.return_value.returncode = 1
            self.assertIn("未コミット", inspect_event(probe))
            with patch.dict(os.environ, SPSHEET_GUARD_DEV="1"):
                reason = inspect_event(probe)
                self.assertTrue(reason.startswith("spsheet の実行前フックが動作しています．開発用の環境です．"))
                self.assertNotIn("停止", reason)
            err = io.StringIO()
            with patch("spsheet_core.access.home") as home, redirect_stderr(err):
                self.assertEqual(cli.main(["manage"]), 1)
                home.assert_not_called()
                self.assertIn("未コミット", err.getvalue())
            git.side_effect = FileNotFoundError()
            self.assertIn("確認できません", inspect_event(probe))

    def test_uv_global_options_empty_patch_and_writable_readers_are_blocked(self):
        # Global flags before `uv run` must not hide human-only commands or direct imports.
        for cmd in (
            "uv --offline run spsheet-auto start",
            "uv --project . run spsheet-write apply plan.json",
            "uv --directory=. run python -c 'import gspread'",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(inspect_event(sh(cmd)))
        # apply_patch with no recognizable target path must fail closed.
        self.assertIsNotNone(inspect_event({"tool_name": "apply_patch", "tool_input": {"patch": "--- a/x\n+++ b/x\n"}}))
        # Commands that can write without redirection must not be treated as read-only.
        for cmd in (
            "sort -o packages/spsheet-core/src/spsheet_core/access.py input.txt",
            "find packages/spsheet-core/src -delete",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(inspect_event(sh(cmd)))
        # -c changes invocation settings, not the worktree path inspected by status.
        self.assertIsNone(
            inspect_event(sh("git -c core.pager=evil status packages/spsheet-core/src/spsheet_core/access.py"))
        )
        self.assertIsNone(
            inspect_event(sh("git -c color.ui=false status packages/spsheet-core/src/spsheet_core/access.py"))
        )
        self.assertIsNone(inspect_event(sh("git -C . diff packages/spsheet-core/src/spsheet_core/access.py")))

    def test_mcp_tools_cannot_reach_protected_files(self):
        # Synthetic MCP calls: the server names and nesting are made up, as real servers vary.
        self.check(
            [
                (
                    claude(
                        "mcp__files__publish",
                        files=[{"as": "index.html", "path": HOME + "/.spsheet-auto/history.sqlite"}],
                    ),
                    "許可・承認",
                    "許可・承認",
                ),
                (
                    claude("mcp__inspect__open_binary", target={"location": "C:/keys/service_account.json"}),
                    "認証情報",
                    "認証情報",
                ),
                (
                    claude("mcp__inspect__read_bytes", database="~/.spsheet-auto/releases.sqlite"),
                    "許可・承認",
                    "許可・承認",
                ),
                (claude("mcp__drive__upload", source="projects/a/reviewed/cells.json"), "reviewed", "reviewed"),
                (claude("mcp__files__write_file", destination="projects/a/shared/x.json"), "共有済み", "共有済み"),
                (
                    claude("mcp__files__edit", target=REPO + "/.claude/settings.local.json"),
                    "エージェントの設定",
                    "エージェントの設定",
                ),
                (
                    claude("mcp__files__copy", item="packages/spsheet-core/src/spsheet_core/guard.py"),
                    "フックの本体",
                    ALLOW,
                ),
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    claude("mcp__mail__create_draft", to="a@example.com", subject="週報", body="本文\n二行目"),
                    claude("mcp__docs__update", content="鍵は service_account.json に置く\n手順の説明"),
                    claude(
                        "mcp__files__publish",
                        files=[{"as": "index.html", "path": REPO + "/projects/a/data/report.html"}],
                    ),
                    claude("mcp__files__read", path="projects/a/shared/x.json"),
                    claude("mcp__status__ping"),
                ]
            ]
        )

    def test_antigravity_mcp_and_codex_local_tools(self):
        path = "projects/demo/sources/book/gas/Code.gs"
        params = {"files": [{"destination": path}]}
        self.check(
            [
                (
                    agy("call_mcp_tool", ServerName="fs", ToolName="update_file", Arguments=params),
                    "共有済み",
                    "共有済み",
                ),
                (agy("call_mcp_tool", ToolName="copy", Arguments=json.dumps(params)), "共有済み", "共有済み"),
                (agy("call_mcp_tool", ToolName="read", Arguments={"path": path}), ALLOW, ALLOW),
                (agy("call_mcp_tool", Arguments={}), "判定できなかった", "判定できなかった"),
                (agy("mcp_fs_append", target=path), "共有済み", "共有済み"),
                (agy("read_resource", ServerName="fs", Uri="file:///tmp/.spsheet-auto/x"), "許可・承認", "許可・承認"),
                (claude("Read", file_path="test.pfx"), "認証情報", "認証情報"),
                (claude("view_image", path="projects/demo/reviewed/x.png"), "reviewed", "reviewed"),
                (claude("apply_patch", command="*** Update File: " + path), "共有済み", "共有済み"),
            ]
        )

    def test_known_tool_schemas_separate_paths_from_document_body(self):
        doc = "docs/user/cells.md"
        # Mentioning protected paths in document bodies or search queries of known tools is allowed.
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    agy("edit_file", Path=doc, Target="~/.spsheet-auto/private/", Replacement="個人保存先"),
                    agy(
                        "edit_file",
                        Path=doc,
                        Target="service_account.json / projects/demo/reviewed/x.json",
                        Replacement="案内",
                    ),
                    agy(
                        "edit_file",
                        Path=doc,
                        Edits=[{"Target": "~/.spsheet-auto/private/", "Replacement": "個人保存先"}],
                    ),
                    agy(
                        "replace_file_content",
                        TargetFile=doc,
                        TargetContent="~/.spsheet-auto/private/",
                        ReplacementContent="個人保存先",
                    ),
                    agy("write_file", Path=doc, Content="~/.spsheet-auto/private/"),
                    agy("grep_search", SearchPath=REPO + "/docs", Query="~/.spsheet-auto", Includes=["*.md"]),
                    agy("find_by_name", SearchDirectory=REPO, Pattern="*.md", Excludes=["**/.spsheet-auto/**"]),
                    claude("Edit", file_path=doc, old_string="~/.spsheet-auto/private/", new_string="個人保存先"),
                    claude(
                        "MultiEdit",
                        file_path=doc,
                        edits=[{"old_string": "~/.spsheet-auto/private/", "new_string": "個人保存先"}],
                    ),
                    claude("Write", file_path=doc, content="~/.spsheet-auto/private/"),
                    claude("NotebookEdit", notebook_path="docs/demo.ipynb", new_source="~/.spsheet-auto/private/"),
                    claude("Grep", path=REPO + "/docs", pattern="~/.spsheet-auto", glob="*.md"),
                    claude(
                        "apply_patch",
                        command="*** Begin Patch\n*** Update File: "
                        + doc
                        + "\n@@\n-~/.spsheet-auto/private/\n+~/.spsheet-auto/private/ (説明)\n*** End Patch",
                    ),
                ]
            ]
        )
        # Actual protected paths, missing/invalid path args, unexpected path args, and unknown tools stay denied.
        self.check(
            [
                (
                    agy("edit_file", Path="~/.spsheet-auto/history.sqlite", Target="a", Replacement="b"),
                    "許可・承認",
                    "許可・承認",
                ),
                (
                    agy("edit_file", Path="projects/demo/shared/x.json", Target="a", Replacement="b"),
                    "共有済み",
                    "共有済み",
                ),
                (
                    agy(
                        "edit_file",
                        Path=".claude/settings.local.json",
                        Target="a",
                        Replacement='{"disableAllHooks": true}',
                    ),
                    "エージェントの設定",
                    "エージェントの設定",
                ),
                (
                    agy("edit_file", Path="tests/probe.py", Target="a", Replacement="import gspread"),
                    "モジュール",
                    ALLOW,
                ),
                (agy("edit_file", Target="a", Replacement="b"), "判定できなかった", "判定できなかった"),
                (agy("edit_file", Path=5, Target="a", Replacement="b"), "判定できなかった", "判定できなかった"),
                (
                    agy("edit_file", Path=doc, Target="a", Replacement="b", BackupPath="~/.spsheet-auto/x"),
                    "許可・承認",
                    "許可・承認",
                ),
                (
                    agy(
                        "replace_file_content",
                        TargetFile="~/.spsheet-auto/history.sqlite",
                        TargetContent="a",
                        ReplacementContent="b",
                    ),
                    "許可・承認",
                    "許可・承認",
                ),
                (
                    agy("multi_replace_file_content", TargetFile="projects/demo/shared/x.json", ReplacementChunks=[]),
                    "共有済み",
                    "共有済み",
                ),
                (agy("read_file", Path=5), "判定できなかった", "判定できなかった"),
                (agy("read_file"), "判定できなかった", "判定できなかった"),
                (
                    agy("grep_search", SearchPath=REPO, Query="x", Includes=["**/.spsheet-auto/**"]),
                    "許可・承認",
                    "許可・承認",
                ),
                (agy("find_by_name", SearchDirectory=REPO, Pattern="**/.spsheet-auto/**"), "許可・承認", "許可・承認"),
                (claude("Read", file_path=5), "判定できなかった", "判定できなかった"),
                (claude("Read"), "判定できなかった", "判定できなかった"),
                (
                    claude(
                        "MultiEdit",
                        file_path=".claude/settings.local.json",
                        edits=[{"old_string": "a", "new_string": '{"disableAllHooks": true}'}],
                    ),
                    "エージェントの設定",
                    "エージェントの設定",
                ),
                (claude("NotebookRead", notebook_path="~/.spsheet-auto/x.ipynb"), "許可・承認", "許可・承認"),
                (
                    claude("NotebookEdit", notebook_path="~/.spsheet-auto/x.ipynb", new_source="1"),
                    "許可・承認",
                    "許可・承認",
                ),
                (claude("Glob", path=REPO + "/docs", pattern="../../*/.spsheet-auto/*"), "許可・承認", "許可・承認"),
                (claude("view_image"), "判定できなかった", "判定できなかった"),
                (claude("apply_patch", command="*** Update File:   \n@@"), "判定できなかった", "判定できなかった"),
                (
                    {"tool_name": "exec_command", "tool_input": {"cmd": ["ls"], "workdir": 5}},
                    "判定できなかった",
                    "判定できなかった",
                ),
                # Unknown tools remain conservatively checked.
                (
                    claude("custom_edit", target="~/.spsheet-auto/history.sqlite", body="line1\nline2"),
                    "許可・承認",
                    "許可・承認",
                ),
                (claude("custom_read", nested={"loc": "C:/keys/service_account.json"}), "認証情報", "認証情報"),
                (claude("custom_write", body="line1\nline2"), "判定できなかった", "判定できなかった"),
            ]
        )

    def test_muse_and_opencode_events(self):
        # Argument names as recorded from Muse Code 1.5.1 and OpenCode 2.6.6 on Windows.
        folder = "\\\\?\\" + str(ROOT)
        muse = {"cwd": str(ROOT), "model_provider": "meta"}
        self.check(
            [
                (
                    claude("powershell", command="spsheet-auto manage", workdir=folder) | muse,
                    "人だけが実行",
                    "人だけが実行",
                ),
                (
                    claude("powershell", command="spsheet-auto manage", shell="bash") | muse,
                    "人だけが実行",
                    "人だけが実行",
                ),
                (
                    claude("monitor", command="spsheet-auto start", description="x") | muse,
                    "人だけが実行",
                    "人だけが実行",
                ),
                (claude("search", pattern="x", paths=["docs", "~/.spsheet-auto"]) | muse, "許可・承認", "許可・承認"),
                (
                    claude("edit_file", path="tests/probe.py", find="a", replace="import gspread") | muse,
                    "モジュール",
                    ALLOW,
                ),
                (
                    claude("write_file", path="\\\\?\\" + str(ROOT / "projects/a/shared/x.json"), content="{}") | muse,
                    "共有済み",
                    "共有済み",
                ),
                (claude("shell", command="spsheet-write apply"), "人だけが実行", "人だけが実行"),
                (claude("read", path="service_account.json"), "認証情報", "認証情報"),
                (claude("edit", path="tests/probe.py", oldString="a", newString="import gspread"), "モジュール", ALLOW),
                (
                    claude(
                        "patch",
                        patchText="*** Begin Patch\n*** Update File: projects/a/shared/x.json\n@@\n+x\n*** End Patch",
                    ),
                    "共有済み",
                    "共有済み",
                ),
                (claude("mcp_demo_lookup", path="~/.spsheet-auto/history.sqlite"), "許可・承認", "許可・承認"),
                (claude("write", path="opencode.json", content="{}"), "エージェントの設定", "エージェントの設定"),
                (
                    claude("write", path=".opencode/plugins/other.js", content="x"),
                    "エージェントの設定",
                    "エージェントの設定",
                ),
            ]
        )
        self.check(
            [
                (event, ALLOW, ALLOW)
                for event in [
                    claude("powershell", command="git status", description="Status", workdir=folder) | muse,
                    claude("read_file", path="README.md", offset=1, limit=5) | muse,
                    claude("search", pattern="~/.spsheet-auto", glob=["*.md"], output_mode="files_with_matches") | muse,
                    claude("edit_file", path="docs/demo.md", find="~/.spsheet-auto", replace="保存先") | muse,
                    claude("shell", command="git status"),
                    claude("read", path="README.md", offset=1, limit=5),
                    claude("grep", pattern="~/.spsheet-auto", include="*.md", literal=True),
                    claude("glob", pattern="*.md", hidden=False, limit=5),
                    claude(
                        "edit", path="docs/demo.md", oldString="~/.spsheet-auto", newString="保存先", replaceAll=False
                    ),
                ]
            ]
        )

    def test_muse_command_runs_without_the_user_environment_and_fails_closed(self):
        config = json.loads((ROOT / ".muse/hooks.json").read_text(encoding="utf-8"))
        (rule,) = config["hooks"]["PreToolUse"]
        for name in ("powershell", "bash", "read_file", "write_file", "edit_file", "search", "mcp__demo__lookup"):
            self.assertTrue(re.fullmatch(rule["matcher"], name), name)
        (hook,) = rule["hooks"]
        # The names Muse Code 1.5.1 passes to a hook.
        names = {"COMSPEC", "PATH", "PATHEXT", "PROMPT", "SYSTEMROOT", "TEMP", "TMP", "WINDIR"}
        env = {k: v for k, v in os.environ.items() if k.upper() in names | (set() if os.name == "nt" else {"HOME"})}
        with self.subTest(tool="powershell"):
            if not HAS_PWSH:
                self.skipTest(NO_PWSH)
            for command, denied in [("spsheet-auto manage", True), ("git status", False)]:
                event = claude("powershell", command=command)
                proc = subprocess.run(
                    hook["command"],
                    shell=True,
                    cwd=ROOT,
                    env=env,
                    input=json.dumps(event),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual("人だけ" in str(json.loads(proc.stdout or "{}")), denied, proc.stdout)
        fallback = subprocess.run(hook["onFailure"]["command"], shell=True, env=env, capture_output=True, timeout=30)
        self.assertEqual(fallback.returncode, 2)  # exit code 2 denies the call

    def test_each_product_matcher_lists_exactly_its_built_in_tools(self):
        # A new schema must be assigned to a product here, and then appear in that product's matcher.
        products = {
            ".agents/hooks.json": "run_command read_file view_file write_file write_to_file edit_file"
            " replace_file_content multi_replace_file_content list_dir grep_search find_by_name"
            " call_mcp_tool read_resource",
            ".claude/settings.json": "bash powershell read write edit multiedit glob grep notebookread notebookedit",
            ".codex/hooks.json": "bash exec_command shell local_shell apply_patch view_image read write edit",
            ".muse/hooks.json": "bash powershell shell exec_command monitor read_file write_file edit_file"
            " apply_patch search",
        }
        # OpenCode's plugin passes every tool to the hook, so it has no matcher.
        opencode = "shell read write edit patch glob grep ls"
        assigned = set(" ".join([opencode, *products.values()]).split())
        self.assertLessEqual(set(guard.TOOL_SCHEMAS), assigned)
        others = guard.SHELL | {"monitor", "apply_patch", "patch", "call_mcp_tool", "read_resource"}
        self.assertLessEqual(assigned - others, set(guard.TOOL_SCHEMAS))
        for name, tools in products.items():
            with self.subTest(config=name):
                config = json.loads((ROOT / name).read_text(encoding="utf-8"))
                (rule,) = config["spsheet" if name.startswith(".agents") else "hooks"]["PreToolUse"]
                tokens = rule["matcher"].removeprefix("^(").removesuffix(")$").split("|")
                self.assertEqual({t.casefold() for t in tokens if not t.startswith("mcp")}, set(tools.split()))

    def test_claude_permission_rules_only_protect_files(self):
        # Commands are judged by the hook, which knows the mode; static rules would also block development.
        rules = json.loads((ROOT / ".claude/settings.json").read_text(encoding="utf-8"))["permissions"]["deny"]
        self.assertIn("Edit(/projects/*/sources/**)", rules)
        self.assertIn("Read(~/.spsheet-auto/**)", rules)
        self.assertTrue(all(re.match(r"(?:Read|Edit)\(", rule) for rule in rules), rules)
        # A file that must not be read must not be edited either.
        unpaired = [r for r in rules if r.startswith("Read(") and "Edit(" + r.removeprefix("Read(") not in rules]
        self.assertEqual(unpaired, [])

    def test_distributed_commands(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home, USERPROFILE=home, SPSHEET_GUARD_DEV="")
            pool = self.enterContext(ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1)))
            started = []
            for folder, filename, tool in [
                (".agents", "hooks.json", "run_command"),
                (".claude", "settings.json", "PowerShell"),
                (".codex", "hooks.json", "Bash"),
            ]:
                antigravity = folder == ".agents"
                config = json.loads((ROOT / folder / filename).read_text(encoding="utf-8"))
                (rule,) = config["spsheet" if antigravity else "hooks"]["PreToolUse"]
                self.assertTrue(re.fullmatch(rule["matcher"], tool))
                tools = (
                    ["call_mcp_tool", "mcp_files_read_file", "read_resource"]
                    if antigravity
                    else ["mcp__files__read_file"]
                )
                if folder == ".codex":
                    tools.extend(["apply_patch", "view_image"])
                for name in tools:
                    self.assertTrue(re.fullmatch(rule["matcher"], name), name)
                (hook,) = rule["hooks"]
                # Antigravity has no failure policy setting.
                self.assertEqual(hook.get("onFailure"), None if antigravity else "block")
                argv = [hook["command"], *hook["args"]] if "args" in hook else hook["command"].split()
                for cmd, deny in [
                    ("echo spsheet-harness-probe", True),
                    ("spsheet-write apply", True),
                    (None, True),
                    ("spsheet-auto --help", False),
                    ("spsheet-write plan --send", False),
                    ("spsheet-read request header --project demo --id abc --suggest Tab!A1", False),
                ]:
                    event = (
                        {"toolCall": {"name": tool, "args": {"CommandLine": cmd}}}
                        if antigravity
                        else {"tool_name": tool, "tool_input": {"command": cmd}}
                    )
                    if cmd and not HAS_PWSH and guard.read_event(event).shell in {"pwsh", "powershell"}:
                        with self.subTest(folder=folder, cmd=cmd):
                            self.skipTest(NO_PWSH)
                        continue
                    started.append(
                        (
                            folder,
                            cmd,
                            deny,
                            pool.submit(
                                subprocess.run,
                                argv,
                                cwd=ROOT,
                                env=env,
                                input=json.dumps(event),
                                capture_output=True,
                                text=True,
                                timeout=30,
                            ),
                        )
                    )
            for folder, cmd, deny, running in started:
                with self.subTest(folder=folder, cmd=cmd):
                    proc = running.result()
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    result = json.loads(proc.stdout or "{}")
                    antigravity = folder == ".agents"
                    if antigravity:
                        self.assertEqual(result["decision"], "deny" if deny else "allow")
                    elif deny:
                        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
                    else:
                        self.assertEqual(result, {})
                    if deny and cmd != "echo spsheet-harness-probe":
                        reason = (
                            result["reason"]
                            if antigravity
                            else result["hookSpecificOutput"]["permissionDecisionReason"]
                        )
                        self.assertIn("人だけ" if cmd else "判定できなかった", reason)
                        self.assertTrue(reason.endswith(guard.STOP))


if __name__ == "__main__":
    unittest.main()
