"""Apps Script sources with synthetic code, keys and spreadsheets only."""

import getpass
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gas_samples import changed_through_another_name
from offline import OfflineProject, text_request
from spsheet_core import access, guard, projects
from spsheet_get import cell_exports, execution, gas, gas_records, gas_redact, gas_scope
from spsheet_get import cli as read
from spsheet_get.redact import Pseudonyms, limited
from tk_support import pump, tk_root

BOUND = "1BoundSheetIdAbCdEfGhIjKlMnOpQrStUvWxYz012"
MASTER = "1MasterSheetId9876543210ZyXwVuTsRqPoNmLkJi"
SLACK = "xoxb-" + "4711" * 3 + "-" + "8642" * 3 + "-QwErTyUiOpAsDfGh"
WEBHOOK = "https://hooks.slack.com/services/T0SYNTH/B0SYNTH/" + "Zx9" * 8
CODE = f"""// Slack通知（担当 山田）token={SLACK}
const SLACK_TOKEN = '{SLACK}';
const PARTS = 'xoxb-' + '{"1357" * 4}-{"2468" * 4}-AbCdEfGh';
const HOOK = "{WEBHOOK}";
const MASTER_ID = "{MASTER}";
const SHEET = '売上明細';
const API = 'https://api.example.test/v1/orders?api_key=' + 'k3y' + 'S3cr3tValue99';

function onEdit(e) {{
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss.getSheetByName(SHEET);
  const master = SpreadsheetApp.openById(MASTER_ID).getSheetByName('顧客台帳');
  const rows = sheet.getRange('A2:F').getValues();
  const total = ss.getRange("'集計表'!B2").getValue();
  const rate = ss.getRangeByName('消費税率');
  const label = rows[0][3] === '完了' ? '処理済み' : `未処理 ${{rows.length}}件`;
  const options = {{method: 'post', contentType: 'application/json',
                   headers: {{Authorization: 'Bearer ' + SLACK_TOKEN, 'X-Api-Key': 'Pa55-w0rd-Synthetic'}},
                   payload: JSON.stringify({{text: '株式会社サンプル 山田様'}})}};
  UrlFetchApp.fetch(HOOK, options);
  UrlFetchApp.fetch('https://user:hunter2@internal.example.test/export?token=abc&sheet=1');
  PropertiesService.getScriptProperties().setProperty('SLACK_SIGNING', 'plain-signing-value');
  const pattern = /田中\\d+/g;
  return [master, total, rate, label, pattern];
}}

function helper(other) {{
  return other.getSheetByName('売上明細');
}}
"""
HTML = """<!DOCTYPE html>
<html><body><h1>顧客一覧（社外秘）</h1>
<input value="<?= customerName ?>" onclick="google.script.run.withSuccessHandler(done).save('山田')">
<script>var rows = <?!= JSON.stringify(data) ?>; const k = 'xoxp-1234567890-abcdefghij';</script>
<!-- 内部メモ：単価は据え置き --></body></html>
"""
MANIFEST = json.dumps(
    {
        "timeZone": "Asia/Tokyo",
        "runtimeVersion": "V8",
        "dependencies": {
            "libraries": [{"userSymbol": "Common", "libraryId": "1LibraryScriptIdQwErTyUiOpAsDfGhJkL", "version": "7"}]
        },
        "oauthScopes": [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/script.external_request",
        ],
        "urlFetchWhitelist": ["https://hooks.slack.com/"],
    }
)
CANARIES = (
    SLACK,
    "1357" * 4,
    WEBHOOK,
    "T0SYNTH",
    "S3cr3tValue99",
    "hunter2",
    "Pa55-w0rd-Synthetic",
    "plain-signing-value",
    "xoxp-1234567890",
    "1LibraryScriptId",
)
TEXT = (
    "山田",
    "株式会社サンプル",
    "売上明細",
    "顧客台帳",
    "集計表",
    "消費税率",
    "社外秘",
    "内部メモ",
    "処理済み",
    "田中",
    "api.example.test/v1",
    BOUND,
    MASTER,
)


def processed(disclosure, key=b"k" * 32, files=None):
    context = gas_redact.Context(Pseudonyms(key), disclosure, BOUND)
    results = gas_redact.process(files or {"Code.gs": CODE, "index.html": HTML, "appsscript.json": MANIFEST}, context)
    return {r.name: r for r in results}


def gas_reader_name():
    """A reader that exists on this machine: the current account (Windows) or primary group (POSIX)."""
    if os.name == "nt":
        return getpass.getuser()
    import grp

    return grp.getgrgid(os.getegid()).gr_name


class RedactionTest(unittest.TestCase):
    def test_an_ordinary_api_address_stays_and_a_random_part_is_hidden(self):
        for path in (
            "api.line.me/v2/bot/message/push",
            "www.googleapis.com/calendar/v3/calendars/primary/events",
            "generativelanguage.googleapis.com/v1beta/models/batchUpdate",
        ):
            with self.subTest(path):
                code = f"UrlFetchApp.fetch('https://{path}');"
                self.assertIn(path, processed("full", files={"a.gs": code})["a.gs"].text)
        for hidden in ("Zq8Xv2Lm9Kp4Rt7Wn3Bc6", "qZxVbNmLkJhGfDsAqWeRtY"):
            with self.subTest(hidden):
                code = f"UrlFetchApp.fetch('https://example.test/v2/bot/{hidden}/push');"
                self.assertNotIn(hidden, processed("full", files={"a.gs": code})["a.gs"].text)

    def test_a_page_whose_statements_go_on_across_html_is_shared(self):
        secret = "xoxb-" + "123456789012-synthetic"
        for page, kept in (
            ("<p><? if (show) { ?>案内<? } ?></p>", "<? if (show) { ?>"),
            ("<ul><? for (const r of rows) { ?><li><?= r ?></li><? } ?></ul>", "<li><?= r ?></li>"),
            ("<ul><? rows.forEach(r => { ?><li><?= r ?></li><? }) ?></ul>", "<? }) ?>"),
            ("<head><?!= include('style'); ?></head>", "<?!= include("),
        ):
            for level in ("limited", "full"):
                with self.subTest(page=page, level=level):
                    self.assertIn(kept, processed(level, files={"p.html": page})["p.html"].text or "")
        page = f"<? if (show) {{ const k = '{secret}'; ?><p>x</p><? }} ?>"
        for level in ("limited", "full"):
            self.assertNotIn(secret, processed(level, files={"p.html": page})["p.html"].text or "")
        self.assertIsNone(processed("full", files={"p.html": "<? if (show) { ?><p>x</p>"})["p.html"].text)

    def test_release_acl_accepts_private_owner_fixture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            nested = root / "fixture" / "nested"
            nested.mkdir(parents=True)
            sample = nested / "sample.txt"
            sample.write_text("synthetic", encoding="utf-8")
            if os.name != "nt":
                for path in (root, root / "fixture", nested):
                    path.chmod(0o700)
                sample.chmod(0o600)
            self.assertTrue(gas.verify_release_acl((root, root / "fixture", nested, sample)))

    def test_release_acl_rejects_another_principals_allow_ace(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            nested = root / "fixture" / "nested"
            nested.mkdir(parents=True)
            sample = nested / "sample.txt"
            sample.write_text("synthetic", encoding="utf-8")
            if os.name == "nt":
                result = subprocess.run(
                    ["icacls.exe", str(root), "/grant", "*S-1-1-0:(OI)(CI)(F)"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0)
            else:
                root.chmod(0o755)
            self.assertFalse(gas.verify_release_acl((root, root / "fixture", nested, sample)))

    def test_release_acl_reader_allows_only_the_shared_tree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "projects" / "demo"
            base, parent = root / "sources", root / "sources" / "label"
            releases, release = parent / "releases", parent / "releases" / "rel-x"
            sample = release / "lib" / "Code.gs"
            sample.parent.mkdir(parents=True)
            sample.write_text("synthetic", encoding="utf-8")
            candidate = Path(temporary) / "private" / "sources" / "pid" / "candidates" / "c1"
            candidate_sample = candidate / "Code.gs"
            candidate.mkdir(parents=True)
            candidate_sample.write_text("synthetic", encoding="utf-8")
            shared = (base, parent, releases, release, release / "lib", sample)
            reader_name = "*S-1-5-11" if os.name == "nt" else gas_reader_name()
            with patch.dict(os.environ, {"SPSHEET_GAS_READER": reader_name}):
                gas._grant_gas_reader(shared, gas._gas_reader())
                self.assertTrue(gas.verify_release_acl(shared))
                if os.name != "nt":
                    import grp

                    gid = grp.getgrgid(os.getegid()).gr_gid
                    self.assertEqual(release.stat().st_gid, gid)
                    self.assertEqual(release.stat().st_mode & 0o777, 0o750)
                    self.assertEqual(sample.stat().st_gid, gid)
                    self.assertEqual(sample.stat().st_mode & 0o777, 0o640)
                    root.chmod(0o755)
                else:
                    result = subprocess.run(
                        ["icacls.exe", str(root), "/grant", "*S-1-1-0:(OI)(CI)(RX)"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 0)
                # The project folder's other-principal check is skipped; owner/link checks remain.
                self.assertTrue(gas.verify_release_acl((root,)))
                # Private candidate areas get no exception even if the reader is granted there.
                gas._grant_gas_reader((candidate, candidate_sample), gas._gas_reader())
                self.assertFalse(gas.verify_release_acl((candidate, candidate_sample)))
            # Unset again, the shared tree's reader access no longer passes.
            self.assertFalse(gas.verify_release_acl(shared))

    def test_release_acl_reader_write_permission_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "projects" / "demo"
            release = root / "sources" / "label" / "releases" / "rel-x"
            sample = release / "Code.gs"
            release.mkdir(parents=True)
            sample.write_text("synthetic", encoding="utf-8")
            reader_name = "*S-1-5-11" if os.name == "nt" else gas_reader_name()
            with patch.dict(os.environ, {"SPSHEET_GAS_READER": reader_name}):
                gas._grant_gas_reader((release, sample), gas._gas_reader())
                self.assertTrue(gas.verify_release_acl((release, sample)))
                if os.name == "nt":
                    result = subprocess.run(
                        ["icacls.exe", str(sample), "/grant:r", "*S-1-5-11:(M)"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 0)
                else:
                    sample.chmod(0o660)
                self.assertFalse(gas.verify_release_acl((release, sample)))

    def test_release_acl_reader_config_errors_are_rejected(self):
        unknown = "no-such-account-spsheet-xyz" if os.name == "nt" else "no-such-group-spsheet-xyz"
        for value in ("", "   ", unknown):
            with (
                self.subTest(value=value),
                patch.dict(os.environ, {"SPSHEET_GAS_READER": value}),
                tempfile.TemporaryDirectory() as temporary,
            ):
                with self.assertRaises(ValueError):
                    gas._gas_reader()
                self.assertFalse(gas.verify_release_acl((Path(temporary),)))
        if os.name == "nt":
            with patch.dict(os.environ, {"SPSHEET_GAS_READER": "*S-1-5-11"}):
                self.assertEqual(gas._gas_reader().sid, "S-1-5-11")

    @unittest.skipUnless(os.name == "nt", "Windows icacls test")
    def test_gas_reader_grant_uses_icacls_argument_list(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return SimpleNamespace(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as temporary:
            sample = Path(temporary) / "Code.gs"
            sample.write_text("synthetic", encoding="utf-8")
            with (
                patch.dict(os.environ, {"SPSHEET_GAS_READER": "*S-1-5-11"}),
                patch.object(gas.subprocess, "run", fake_run),
            ):
                gas._grant_gas_reader((sample,), gas._gas_reader())
            argv, kwargs = calls[0]
            self.assertTrue(argv[0].endswith("icacls.exe"))
            self.assertEqual(argv[1], str(sample))
            self.assertIn("/grant:r", argv)
            self.assertIn("*S-1-5-11:(RX)", argv)
            self.assertFalse(kwargs.get("shell"))
            with (
                patch.dict(os.environ, {"SPSHEET_GAS_READER": "*S-1-5-11"}),
                patch.object(gas.subprocess, "run", lambda argv, **kw: SimpleNamespace(returncode=1, stderr="denied")),
            ):
                with self.assertRaises(OSError):
                    gas._grant_gas_reader((sample,), gas._gas_reader())

    @unittest.skipUnless(os.name == "nt", "Windows ACL")
    def test_staged_tree_grant_is_one_call_and_deny_fails_verification(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SPSHEET_GAS_READER": "*S-1-5-11"}):
            folder = Path(tmp) / "sources" / "demo" / "releases"
            folder.parent.mkdir(parents=True)
            folder.mkdir(mode=0o700)
            for i in range(200):
                (folder / f"{i}.gs").touch()
            paths = (folder, *folder.iterdir())
            with patch.object(gas.subprocess, "run", wraps=gas.subprocess.run) as run:
                gas._grant_gas_reader(paths, gas._gas_reader(), staged_tree=True)
                self.assertEqual(run.call_count, 1)
            self.assertTrue(gas.verify_release_acl(paths))
            gas.subprocess.run(
                ["icacls.exe", str(paths[1]), "/deny", "*S-1-5-11:(R)"], capture_output=True, check=True, timeout=10
            )
            self.assertFalse(gas.verify_release_acl(paths))

    def test_release_relative_names_reject_portability_and_prefix_collisions(self):
        for names in (("Code.gs", "code.GS"), ("é.gs", "e\u0301.gs"), ("lib", "lib/Code.gs"), ("a.gs/b.js", "A.GS")):
            with self.subTest(names=names), self.assertRaises(ValueError):
                gas.validate_relative_names(names)

    def test_limited_hides_credentials_and_business_text_but_keeps_structure(self):
        results = processed("limited")
        output = "".join(r.text for r in results.values())
        for value in CANARIES + TEXT:
            self.assertNotIn(value, output)
        code = results["Code.gs"].text
        self.assertEqual(code.count("\n"), CODE.count("\n"))  # line numbers survive
        for kept in (
            "SpreadsheetApp.getActiveSpreadsheet()",
            "UrlFetchApp.fetch(HOOK, options)",
            ".getValues()",
            "getRange('A2:F')",
            "method: 'post'",
            "'application/json'",
            "Authorization: 'Bearer ' + SLACK_TOKEN",
            "setProperty('SLACK_SIGNING', '〈秘密〉')",
            "https://internal.example.test/〈秘密〉",
            "rows.length",
            "function onEdit(e)",
            "/〈正規表現_",
        ):
            self.assertIn(kept, code)
        self.assertIn("// 〈コメント〉", code)
        self.assertIn("〈未解決シート_", code)  # helper(other): the spreadsheet is unknown
        self.assertGreaterEqual(results["Code.gs"].counts["secret"], 7)
        page = results["index.html"].text
        self.assertIn("<?= customerName ?>", page)
        self.assertIn("<?!= JSON.stringify(data) ?>", page)
        self.assertIn("google.script.run.withSuccessHandler(done).save(", page)
        manifest = json.loads(results["appsscript.json"].text)
        self.assertEqual(manifest["timeZone"], "Asia/Tokyo")
        self.assertIn("https://www.googleapis.com/auth/script.external_request", manifest["oauthScopes"])
        self.assertEqual(manifest["urlFetchWhitelist"], ["https://hooks.slack.com/〈秘密〉"])

    def test_full_keeps_text_but_never_credentials(self):
        results = processed("full")
        output = "".join(r.text for r in results.values())
        for value in CANARIES:
            self.assertNotIn(value, output)
        code = results["Code.gs"].text
        for kept in ("売上明細", "'集計表'!B2", "消費税率", "株式会社サンプル 山田様", "/田中\\d+/g"):
            self.assertIn(kept, code)
        self.assertIn("// Slack通知（担当 山田）〈秘密〉", code)
        self.assertIn("顧客一覧（社外秘）", results["index.html"].text)
        # The master file's limit is not "full": its ID and tab names keep their labels.
        names = Pseudonyms(b"k" * 32)
        for hidden in (MASTER, "顧客台帳"):
            self.assertNotIn(hidden, code)
        self.assertIn(names.sheet(MASTER, "顧客台帳"), code)
        self.assertIn(names.spreadsheet(MASTER), code)
        context = gas_redact.Context(names, "full", BOUND, {BOUND, MASTER})
        both = gas_redact.process({"Code.gs": CODE}, context)[0].text
        self.assertIn("顧客台帳", both)
        self.assertIn(MASTER, both)
        self.assertEqual(context.revealed, {BOUND, MASTER})

    def test_modern_syntax_is_kept_as_code(self):
        source = (
            "class R { #n = 0; get size() { return this.#n; } }\n"
            "async function run({a, ...rest}) { const re = /[/\\]]+/u; const v = rest?.items?.(a) ?? 10n;\n"
            "  const s = `x ${`y ${a}`} z`; label: for (const k of []) { continue label; } return re; }\n"
            "var b = 1\n(function () {})()\n"
        )
        for mode in ("limited", "full"):
            result = processed(mode, files={"Modern.gs": source})["Modern.gs"]
            self.assertIsNotNone(result.text, result.reason)
            self.assertEqual(result.counts["unknown"], 0)
            self.assertIn("rest?.items?.(a) ?? 10n", result.text)
            self.assertIn("this.#n", result.text)

    def test_unparsable_and_unknown_files_are_withheld(self):
        results = processed(
            "full",
            files={
                "Broken.gs": "const t = 'xoxb-unterminated;\nfunction (",
                "View.html": "<div><?= if (a > b) { ?></div>",
                "appsscript.json": "{not json",
                "Notes.txt": "社外秘",
            },
        )
        for result in results.values():
            self.assertIsNone(result.text, result.name)
            self.assertTrue(result.reason)

    def test_manifest_hides_sensitive_fields_even_in_full_disclosure(self):
        source = json.dumps(
            {
                "timeZone": "Asia/Tokyo",
                "dependencies": {"libraries": [{"userSymbol": "Calendar", "libraryId": "synthetic-id"}]},
                "api_token": "short-synthetic-token",
                "customerPrivateCode": 53917,
            }
        )
        output = gas_redact.manifest(
            "appsscript.json", source, gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND)
        ).text
        self.assertIsNotNone(output)
        self.assertIn('"timeZone": "Asia/Tokyo"', output)
        self.assertIn('"userSymbol": "Calendar"', output)
        self.assertNotIn("api_token", output)
        self.assertNotIn("short-synthetic-token", output)

    def test_limited_manifest_drops_unknown_business_fields(self):
        source = json.dumps(
            {
                "timeZone": "Asia/Tokyo",
                "customerAcme": {"privateCaseId": 53917},
                "oauthScopes": ["https://www.googleapis.com/auth/script.external_request"],
            }
        )
        output = gas_redact.manifest(
            "appsscript.json", source, gas_redact.Context(Pseudonyms(b"k" * 32), "limited", BOUND)
        ).text
        self.assertNotIn("customerAcme", output)
        self.assertNotIn("privateCaseId", output)
        self.assertNotIn("53917", output)
        self.assertIn("timeZone", output)
        self.assertIn("oauthScopes", output)

    def test_labels_are_per_project_and_per_spreadsheet(self):
        one, two = Pseudonyms(b"a" * 32), Pseudonyms(b"b" * 32)
        self.assertEqual(one.sheet(BOUND, "売上明細"), Pseudonyms(b"a" * 32).sheet(BOUND, "売上明細"))
        self.assertNotEqual(one.sheet(BOUND, "売上明細"), one.sheet(MASTER, "売上明細"))
        self.assertNotEqual(one.sheet(BOUND, "売上明細"), two.sheet(BOUND, "売上明細"))
        self.assertNotEqual(one.spreadsheet(BOUND), two.spreadsheet(BOUND))

    def test_sheets_and_apps_script_use_the_same_labels(self):
        names = Pseudonyms(b"k" * 32)
        document = {
            "format_version": 2,
            "spreadsheets": [
                {
                    "spreadsheet_id": BOUND,
                    "title": "売上",
                    "named_ranges": [{"name": "消費税率", "range": "'集計表'!B1"}],
                    "sheets": [{"name": "売上明細", "sheet_id": 1}, {"name": "集計表", "sheet_id": 2}],
                },
                {
                    "spreadsheet_id": MASTER,
                    "title": "台帳",
                    "sheets": [{"name": "顧客台帳", "sheet_id": 5}, {"name": "売上明細", "sheet_id": 6}],
                },
            ],
        }
        structure = limited(document, (), names)
        books = {s["spreadsheet_id"]: [sheet["name"] for sheet in s["sheets"]] for s in structure["spreadsheets"]}
        script = gas_redact.process({"Code.gs": CODE}, gas_redact.Context(names, "limited", BOUND))[0]
        refs = {(r["spreadsheet"], r["target"]) for r in script.references if r["target"]}
        bound, master = names.spreadsheet(BOUND), names.spreadsheet(MASTER)
        self.assertEqual(set(books), {bound, master})
        self.assertIn((bound, books[bound][0]), refs)  # getSheetByName(SHEET) on the bound file
        self.assertIn((bound, books[bound][1]), refs)  # getRange("'集計表'!B2")
        self.assertIn((master, books[master][0]), refs)  # openById(MASTER_ID).getSheetByName('顧客台帳')
        self.assertIn((bound, structure["spreadsheets"][0]["named_ranges"][0]["name"]), refs)
        # The same tab name in another file is another tab.
        self.assertNotEqual(books[bound][0], books[master][1])
        unresolved = [r for r in script.references if not r["resolved"]]
        self.assertEqual([r["api"] for r in unresolved], ["getSheetByName"])
        self.assertTrue(unresolved[0]["target"].startswith("〈未解決シート_"))
        self.assertNotIn("売上明細", str(structure) + str(script.references))

    def test_full_masks_unparsed_ranges_unless_the_target_book_allows_disclosure(self):
        source = f"""function read(unknown) {{
          const other = SpreadsheetApp.openById("{MASTER}");
          other.getRange("Payroll-2026!B2");
          other.getRange("'Payroll'!invalid");
          other.getRangeList(["Payroll-2026!A1", `Payroll-2026!D2`]);
          unknown.getRange("Private-2026!B2");
          other.getRange("B2");
        }}"""
        names = Pseudonyms(b"k" * 32)
        for allowed in ({BOUND}, {BOUND, MASTER}):
            context = gas_redact.Context(names, "full", BOUND, allowed)
            result = gas_redact.process({"Code.gs": source}, context)[0]
            self.assertNotIn("Private-2026", result.text)
            self.assertIn('other.getRange("B2")', result.text)
            self.assertNotIn("Payroll", str(result.references))
            refs = [r for r in result.references if r["api"] == "getRange"]
            self.assertEqual([r["resolved"] for r in refs], [False, False, False])
            self.assertEqual(sum(r["api"] == "getRangeList" and not r["resolved"] for r in result.references), 2)
            if MASTER in allowed:
                self.assertIn("Payroll-2026!B2", result.text)
                self.assertIn("'Payroll'!invalid", result.text)
            else:
                self.assertNotIn("Payroll", result.text)
                self.assertNotIn(MASTER, context.revealed)

    def test_selected_books_decide_disclosure_without_observing_revisions(self):
        class FakeStore:
            def __init__(self):
                self.rev = {BOUND: 3, MASTER: 5}

            def policy_revision(self, book):
                return self.rev[book]

        store = FakeStore()
        revisions = gas_redact.BookRevisions(store)
        selected = gas_redact.SelectedBooks({BOUND}, revisions)
        self.assertFalse(None in selected)
        self.assertNotIn(MASTER, selected)  # unchecked: no detail
        self.assertFalse(selected.allows(MASTER))
        self.assertEqual(revisions.versions, {})  # deciding alone observes nothing
        self.assertIn(BOUND, selected)
        self.assertTrue(selected.allows(BOUND))
        self.assertEqual(revisions.versions, {})
        selected.books.add(MASTER)
        self.assertIn(MASTER, selected)
        self.assertEqual(revisions.versions, {})
        # The revision is observed when the context actually shows the book in detail.
        context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, selected, revisions=revisions)
        self.assertTrue(context.reveals(BOUND))
        self.assertEqual(revisions.versions, {BOUND: 3})
        self.assertTrue(context.reveals(MASTER))
        self.assertEqual(revisions.versions, {BOUND: 3, MASTER: 5})
        store.rev[MASTER] = 6
        self.assertTrue(revisions.changed({MASTER}))
        selected.books.discard(MASTER)
        self.assertNotIn(MASTER, selected)
        self.assertTrue(revisions.changed({MASTER}))  # the first observation is kept either way

    def test_detected_references_are_seen_even_when_masked(self):
        context = gas_redact.Context(Pseudonyms(b"k" * 32), "limited", BOUND)
        gas_redact.process({"Code.gs": CODE}, context)
        self.assertIn(MASTER, context.seen)
        self.assertIn(BOUND, context.seen)
        self.assertEqual(context.revealed, set())

    def test_reassigned_constant_is_recorded_unresolved_but_masking_unchanged(self):
        names = Pseudonyms(b"k" * 32)
        cases = {
            "object member": (f"const C = {{id: '{BOUND}'}}\nC.id = '{MASTER}';\nSpreadsheetApp.openById(C.id);\n"),
            "plain name": (f"let X = '{BOUND}';\nX = '{MASTER}';\nSpreadsheetApp.openById(X);\n"),
        }
        for label, source in cases.items():
            with self.subTest(label=label):
                result = gas_redact.process({"Code.gs": source}, gas_redact.Context(names, "limited", BOUND))[0]
                refs = [r for r in result.references if r["api"] == "openById"]
                self.assertEqual(len(refs), 2, result.references)
                self.assertEqual([r["resolved"] for r in refs], [False, False])
                self.assertEqual([r["spreadsheet"] for r in refs], [None, None])
                # 伏せ字の判定は変えない: 実IDは本文にも残さない．
                self.assertNotIn(BOUND, result.text)
                self.assertNotIn(MASTER, result.text)

        # 一意に決まる定数と直接リテラルは，従来どおり解決済みとして記録する．
        unique = f"const C = {{id: '{BOUND}'}}\nSpreadsheetApp.openById(C.id);\nSpreadsheetApp.openById('{MASTER}');\n"
        result = gas_redact.process({"Code.gs": unique}, gas_redact.Context(names, "limited", BOUND))[0]
        refs = [r for r in result.references if r["api"] == "openById"]
        self.assertEqual([r["resolved"] for r in refs], [True, True])
        self.assertEqual([r["spreadsheet"] for r in refs], [names.spreadsheet(BOUND), names.spreadsheet(MASTER)])

    def test_open_calls_without_same_file_literal_record_unresolved_at_call(self):
        names = Pseudonyms(b"k" * 32)
        files = {
            "Defs.gs": f"const SHARED_ID = '{MASTER}';\n",
            "Main.gs": "\n".join(
                [
                    "SpreadsheetApp.openById(SHARED_ID);",
                    "function byParam(id) { SpreadsheetApp.openById(id); }",
                    "function byCall() { return SpreadsheetApp.openById(makeId()); }",
                    "function byUrl(url) { return SpreadsheetApp.openByUrl(url); }",
                    "SpreadsheetApp.openById('short');",
                ]
            )
            + "\n",
        }
        results = {r.name: r for r in gas_redact.process(files, gas_redact.Context(names, "limited", BOUND))}
        main_refs = [r for r in results["Main.gs"].references if r["api"] in ("openById", "openByUrl")]
        self.assertEqual(
            [(r["api"], r["line"], r["spreadsheet"], r["resolved"]) for r in main_refs],
            [
                ("openById", 1, None, False),
                ("openById", 2, None, False),
                ("openById", 3, None, False),
                ("openByUrl", 4, None, False),
                ("openById", 5, None, False),
            ],
        )
        # 定義側ファイルでは既存どおり解決済みとして記録する（追跡範囲は広げない）．
        defs_refs = [r for r in results["Defs.gs"].references if r["api"] == "openById"]
        self.assertEqual(
            [(r["line"], r["spreadsheet"], r["resolved"]) for r in defs_refs], [(1, names.spreadsheet(MASTER), True)]
        )
        self.assertNotIn(MASTER, results["Main.gs"].text)

    def test_each_file_records_the_books_it_reveals_whatever_their_order(self):
        # Two files show the same referenced book in detail. Each file records that book
        # independently, so excluding the first file from a share cannot drop the book
        # from the set the remaining shared files actually disclosed (and its version
        # check); the context still keeps the whole run's set.
        reveal = f"function report() {{ return SpreadsheetApp.openById('{MASTER}').getSheetByName('顧客台帳'); }}\n"
        broken = f"function broken() {{ return SpreadsheetApp.openById('{MASTER}').getSheetByName('顧客台帳'; }}\n"
        files = {"A.gs": reveal, "B.gs": reveal, "Broken.gs": broken}
        for order in (files, dict(reversed(list(files.items())))):
            with self.subTest(order=list(order)):
                context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, {BOUND, MASTER})
                results = {r.name: r for r in gas_redact.process(order, context)}
                for name in ("A.gs", "B.gs"):
                    self.assertIn(MASTER, results[name].text)
                    self.assertIn("顧客台帳", results[name].text)
                    self.assertEqual(results[name].revealed, frozenset({MASTER}), name)
                self.assertIsNone(results["Broken.gs"].text)
                self.assertEqual(results["Broken.gs"].revealed, frozenset())
                self.assertEqual(context.revealed, {MASTER})

                def disclosed(names):
                    bundle = gas.Bundle(
                        BOUND,
                        "",
                        Path("synthetic"),
                        "full",
                        "",
                        [results[name] for name in names],
                        [],
                        frozenset(context.revealed),
                    )
                    return bundle.disclosed_books()

                self.assertEqual(disclosed(["B.gs"]), frozenset({MASTER}))  # first revealing file excluded
                self.assertEqual(disclosed(["Broken.gs"]), frozenset())  # withheld body discloses nothing
                self.assertEqual(disclosed(["A.gs", "B.gs", "Broken.gs"]), frozenset({MASTER}))

    def test_range_sheet_prefix_preserves_quotes_and_rejects_unquoted_special_names(self):
        names = Pseudonyms(b"k" * 32)
        names.remember(
            BOUND,
            {
                "sheets": [
                    {"sheet_id": 1, "name": "集計表"},
                    {"sheet_id": 2, "name": "2026-04"},
                    {"sheet_id": 3, "name": "重要!集計"},
                ]
            },
        )
        source = (
            "function read() {\n"
            "  const ss = SpreadsheetApp.getActiveSpreadsheet();\n"
            "  ss.getRange(\"'2026-04'!B2\");\n"
            "  ss.getRange(\"'重要!集計'!C3\");\n"
            "  ss.getRange('集計表!D4');\n"
            "  ss.getRange('2026-04!E5');\n"
            "  ss.getRange('重要!集計!F6');\n"
            "  ss.getRange('!G7');\n"
            "}\n"
        )
        result = gas_redact.process({"Code.gs": source}, gas_redact.Context(names, "limited", BOUND))[0]
        summary = names.sheet(BOUND, "集計表")
        month = names.sheet(BOUND, "2026-04")
        important = names.sheet(BOUND, "重要!集計")
        self.assertIn(f"ss.getRange(\"'{month}'!B2\");", result.text)
        self.assertIn(f"ss.getRange(\"'{important}'!C3\");", result.text)
        self.assertIn(f"ss.getRange('{summary}!D4');", result.text)
        self.assertNotIn(f"{month}!E5", result.text)
        self.assertNotIn(f"{important}!F6", result.text)
        self.assertNotIn("!G7", result.text)
        self.assertIn("〈文字列_", result.text)


PROJECT_FILES = {
    "Config.gs": f"""const CONFIG = {{
  MASTER_ID: '{MASTER}',
  ORDER_SHEET: '受注',
  SUMMARY_SHEET: '月次集計',
  CUSTOMER_SHEET: '顧客マスタ',
}};
const STATUS_DONE = '出荷済';
""",
    "Menu.gs": """function onOpen() {
  SpreadsheetApp.getUi().createMenu('受注管理').addItem('月次集計を更新', 'updateSummary').addToUi();
}
""",
    "Main.gs": """function onEdit(e) {
  const sheet = e.range.getSheet();
  if (sheet.getName() !== CONFIG.ORDER_SHEET) return;
}
function updateSummary() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const orders = ss.getSheetByName(CONFIG.ORDER_SHEET).getDataRange().getValues();
  const customers = SpreadsheetApp.openById(CONFIG.MASTER_ID).getSheetByName(CONFIG.CUSTOMER_SHEET).getDataRange();
  const summary = ss.getSheetByName(CONFIG.SUMMARY_SHEET);
  summary.getRange('B2').setFormula("=SUMIFS('受注'!F:F,'受注'!E:E,\\"出荷済\\")");
  summary.getRange('C2:C3').setFormulas([['=COUNTA(受注!A:A)'], ['=1+1']]);
  switch (summary.getName()) { case '月次集計': break; }
  return [orders, customers];
}
""",
    "Slack.gs": """function notifySlack() {
  const props = PropertiesService.getScriptProperties();
  UrlFetchApp.fetch(props.getProperty('SLACK_WEBHOOK_URL'), {method: 'post'});
  props.setProperties({LAST_RUN: 'x', owner: 'sato@example.co.jp'});
  const basic = Utilities.base64Encode('admin:Sup3rSecretPw');
  const signature = Utilities.computeHmacSha256Signature(body, 'signing-secret-value');
}
""",
}


class AnalysisTest(unittest.TestCase):
    """A typical bound project: a config object, a custom menu, onEdit, formulas and Slack."""

    def full(self, source, name="Main.gs", disclosure="full"):
        context = gas_redact.Context(Pseudonyms(b"k" * 32), disclosure, BOUND, {BOUND})
        return gas_redact.process({name: source}, context)[0].text

    def test_credentials_that_reach_their_use_through_variables_are_hidden(self):
        store = "PropertiesService.getScriptProperties()"
        for source in (
            f"const v = 'plain-value'; {store}.setProperty('A', v);",
            f"const v = 'plain-value'; {store}.setProperties({{A: v}});",
            f"const all = {{A: 'plain-value'}}; {store}.setProperties(all);",
            "const v = 'plain-value'; Utilities.base64Encode('admin:' + v);",
            "const a = 'xoxb-1234'; const b = '5678-plain-value'; const c = a + b;",
            "const a = 'xoxb-1234'; const b = '5678-plain-value'; const c = `${a}${b}`;",
            "const dbPass = 'plain-value';",
            "const pw = 'plain-value';",
        ):
            with self.subTest(source):
                self.assertNotIn("plain-value", self.full(source))
        # A tab name or a file ID keeps its meaning, although it is also stored or joined.
        kept = (
            f"const TAB = '売上'; SpreadsheetApp.getActive().getSheetByName(TAB); {store}.setProperty('tab', TAB); "
            f"const ID = '{BOUND}'; SpreadsheetApp.openById(ID); const P = 'report_'; log(P + ID);"
        )
        self.assertIn("const TAB = '売上'", self.full(kept))
        self.assertIn(f"const ID = '{BOUND}'", self.full(kept))

    def test_an_address_is_shared_as_written_except_for_its_secrets(self):
        for query in ("q=x%26y&z=1", "q=a+b", "q=a%2Bb", "flag&z=1"):
            source = f"const u = 'https://e.example.test/a?{query}';"
            self.assertEqual(self.full(source), source)
        shown = self.full("const u = 'https://e.example.test/a?q=x%26y&token=plain-value&r=xoxb%2D123456789012';")
        self.assertIn("q=x%26y", shown.replace("〈秘密〉", "q=x%26y"))
        self.assertNotIn("plain-value", shown)
        self.assertNotIn("123456789012", shown)

    def test_scriptlets_inside_the_strings_of_a_page_script_survive(self):
        page = "<script>var a = '山田<?= name ?>'; var token = 'plain<?= t ?>'; var c = `x<?= y ?>`;</script>"
        for disclosure in ("limited", "full"):
            shown = self.full(page, "P.html", disclosure)
            for kept in ("<?= name ?>", "<?= t ?>", "<?= y ?>"):
                self.assertIn(kept, shown)
            self.assertNotIn("plain", shown)
            self.assertEqual("山田" in shown, disclosure == "full")

    def test_one_name_has_one_pseudonym_in_every_formula(self):
        shown = self.full(
            "function f(s) { s.getRange('A1').setFormula('=TaxRate+Other'); s.getRange('A2').setFormula('=Third+TaxRate'); }",
            disclosure="limited",
        )
        self.assertIn("'=識別子1+識別子2'", shown)
        self.assertIn("'=識別子3+識別子1'", shown)

    def test_a_formula_whose_equals_sign_comes_from_elsewhere_is_still_a_formula(self):
        book = "const s = SpreadsheetApp.openById('" + MASTER + "').getSheets()[0]; const tab = 'SecretTab';"
        for prefix in ("const p = '=';", "const p = eq(); function eq() { return '='; }", "const p = x ? '=' : '';"):
            source = f"{prefix} {book} s.getRange('A1').setValue(p + tab + '!A1');"
            context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND)
            (result,) = gas_redact.process({"Main.gs": source}, context)
            with self.subTest(prefix):
                self.assertNotIn("SecretTab", result.text)

    def test_config_objects_menus_comparisons_and_formulas_keep_their_meaning(self):
        names = Pseudonyms(b"k" * 32)
        structure = limited(
            {
                "format_version": 2,
                "spreadsheets": [
                    {
                        "spreadsheet_id": BOUND,
                        "sheets": [{"name": "受注", "sheet_id": 0}, {"name": "月次集計", "sheet_id": 1}],
                    },
                    {"spreadsheet_id": MASTER, "sheets": [{"name": "顧客マスタ", "sheet_id": 0}]},
                ],
            },
            (),
            names,
        )
        context = gas_redact.Context(names, "limited", BOUND)
        results = {r.name: r for r in gas_redact.process(PROJECT_FILES, context)}
        output = "".join(r.text for r in results.values())
        orders, summary, customers = (
            names.sheet(BOUND, "受注"),
            names.sheet(BOUND, "月次集計"),
            names.sheet(MASTER, "顧客マスタ"),
        )
        self.assertIn(f"ORDER_SHEET: '{orders}'", results["Config.gs"].text)
        self.assertIn(f"CUSTOMER_SHEET: '{customers}'", results["Config.gs"].text)
        self.assertIn(f"MASTER_ID: '{names.spreadsheet(MASTER)}'", results["Config.gs"].text)
        self.assertIn(".addItem('〈文字列_", results["Menu.gs"].text)
        self.assertIn("'updateSummary')", results["Menu.gs"].text)
        self.assertIn(f"case '{summary}'", results["Main.gs"].text)
        # Formulas follow the structure's rules: tab labels shared, literals hidden.
        self.assertIn(f"=SUMIFS('{orders}'!F:F,'{orders}'!E:E,\\\"〈伏せ字〉\\\")", results["Main.gs"].text)
        self.assertIn(f"=COUNTA({orders}!A:A)", results["Main.gs"].text)
        for value in (
            "受注",
            "月次集計",
            "顧客マスタ",
            "出荷済",
            "受注管理",
            "Sup3rSecretPw",
            "sato@",
            "signing-secret",
            MASTER,
        ):
            self.assertNotIn(value, output)
        refs = {(r["api"], r["target"]) for r in results["Config.gs"].references}
        self.assertIn(("getSheetByName", customers), refs)
        self.assertEqual(
            [[s["name"] for s in book["sheets"]] for book in structure["spreadsheets"]],
            [[orders, summary], [customers]],
        )

    def test_full_disclosure_still_hides_credentials_in_calls_and_properties(self):
        context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND)
        output = "".join(r.text for r in gas_redact.process(PROJECT_FILES, context))
        for value in ("Sup3rSecretPw", "signing-secret-value", "sato@example.co.jp", MASTER, "顧客マスタ"):
            self.assertNotIn(value, output)
        for value in ("受注", "'月次集計'", "=SUMIFS('受注'!F:F", "受注管理"):
            self.assertIn(value, output)

    def test_a_long_tab_name_is_a_name_and_not_a_credential(self):
        tab, token = "backup_20261223_master", "xoxb-" + "123456789012-synthetic"
        source = f"function f() {{ SpreadsheetApp.getActive().getSheetByName('{tab}'); }}"
        self.assertIn(tab, self.full(source))
        limited = self.full(source, disclosure="limited")
        self.assertNotIn(tab, limited)
        self.assertNotIn("〈秘密〉", limited)
        self.assertNotIn(token, self.full(source.replace(tab, token)))

    def test_tab_labels_ignore_case_and_unicode_form(self):
        names = Pseudonyms(b"k" * 32)
        names.remember(BOUND, {"sheets": [{"name": "Orders", "sheet_id": 0}, {"name": "ガ", "sheet_id": 1}]})
        self.assertEqual(names.sheet(BOUND, "Orders"), names.sheet(BOUND, "orders"))
        self.assertEqual(names.sheet(BOUND, "ガ"), names.sheet(BOUND, "ガ"))  # composed and decomposed
        self.assertNotEqual(names.sheet(BOUND, "Orders"), names.sheet(MASTER, "Orders"))


class FolderTest(OfflineProject):
    project_name = "売上・返品（12月）"

    def place(self, folder, files):
        for name, body in files.items():
            path = folder / "gas" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")

    def test_source_import_rejects_linked_destination_parent(self):
        folder = gas.ensure_folder(self.project, BOUND, "Synthetic")
        outside = self.folder / "outside"
        outside.mkdir()
        try:
            (folder / "gas" / "nested").symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        source_root = self.folder / "source"
        nested = source_root / "nested"
        nested.mkdir(parents=True)
        source = nested / "new.gs"
        source.write_text("synthetic", encoding="utf-8")
        review = object.__new__(gas.GasReview)
        review.project = self.project
        review.bundle = SimpleNamespace(folder=folder)
        review.root = None

        with patch("tkinter.messagebox.showerror") as showerror:
            review._copy_sources([source], source_root)

        self.assertFalse((outside / "new.gs").exists())
        showerror.assert_called_once()

    def test_folders_are_created_outside_the_workspace_and_found_by_id(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上/管理:2026")
        self.assertTrue(folder.is_relative_to(self.home))
        self.assertTrue((folder / "gas").is_dir())
        self.assertTrue((folder.parent / gas.STANDALONE / "gas").is_dir())
        self.assertEqual(gas.ensure_folder(self.project, BOUND, "改名後のタイトル"), folder)
        self.assertNotEqual(gas.ensure_folder(self.project, MASTER, "売上/管理:2026"), folder)
        self.assertFalse(any(Path("projects").rglob("spreadsheet.json")))

    def test_private_root_and_registration_survive_project_rename(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": CODE})
        root_before = gas.private_root(self.project)
        id_before = gas_records.gas_project_id(self.project, create=False)
        code, _store = self.request("--id", BOUND, review=self.confirm())
        self.assertEqual(code, 0, self.err.getvalue())
        renamed = Path("projects") / "renamed-case"
        self.project.rename(renamed)
        moved = projects.project("renamed-case")
        self.assertEqual(gas.private_root(moved), root_before)
        self.assertEqual(gas_records.gas_project_id(moved, create=False), id_before)
        self.assertEqual(gas.ensure_folder(moved, BOUND, "合成"), folder)
        # The already-shared release still verifies at its new project location.
        active = gas.verify(moved, BOUND, cell_exports.project_pseudonyms(moved))
        self.assertTrue(active.resolve().is_relative_to(moved.resolve()))
        self.assertIsNotNone(gas_records.gas_receipt(active))

    def test_renamed_project_keeps_reader_acl_on_the_shared_tree(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": CODE})
        reader_name = "*S-1-5-11" if os.name == "nt" else gas_reader_name()
        with patch.dict(os.environ, {"SPSHEET_GAS_READER": reader_name}):
            code, _store = self.request("--id", BOUND, review=self.confirm())
            self.assertEqual(code, 0, self.err.getvalue())
            renamed = Path("projects") / "renamed-reader"
            self.project.rename(renamed)
            moved = projects.project("renamed-reader")
            active = gas.verify(moved, BOUND, cell_exports.project_pseudonyms(moved))
            base = moved.absolute() / "sources"
            parent = base / active.parent.parent.name
            shared = (base, parent, parent / "releases", active, *active.rglob("*"))
            self.assertTrue(gas.verify_release_acl(shared))
            retained = gas.private_root(moved) / "archive" / active.name
            self.assertTrue(gas.verify_release_acl((retained, *retained.rglob("*"))))

    def test_unmigrated_legacy_registration_stops_marker_creation(self):
        legacy_id = "project-" + "cd" * 16
        with cell_exports._registry() as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS gas_projects (path TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL)")
            db.execute(
                "INSERT INTO gas_projects VALUES (?,?)",
                (os.path.normcase(str(self.project.absolute().resolve())), legacy_id),
            )
        marker = self.project / cell_exports.PROJECT_ID_FILE
        self.assertFalse(marker.exists())
        with self.assertRaises(ValueError) as caught:
            cell_exports.gas_project_id(self.project)
        self.assertIn("migrate_history", str(caught.exception))
        self.assertFalse(marker.exists())
        with self.assertRaises(ValueError):
            cell_exports.gas_project_id(self.project, create=False)

    def test_structure_request_prepares_the_drop_folder_with_the_same_labels(self):
        seen = {}

        def extract(_client, args, reviewed=None, titles=None):
            seen["pseudonyms"] = args.pseudonyms
            titles[args.spreadsheet_id] = "合成の売上ブック"
            return "{}", 0

        self.history().update(BOUND, {"structure": ("許可", 0)})
        with (
            patch.object(execution.structure, "extract", side_effect=extract),
            patch("spsheet_core.google.reader"),
            patch.object(execution, "_choose_structure_disclosure", side_effect=AssertionError),
        ):
            self.assertEqual(
                read.main(["request", "structure", BOUND, "--project", self.project.name]), 0, self.err.getvalue()
            )
        folder = gas.find(gas.private_root(self.project), BOUND)
        self.assertIn("合成の売上ブック", folder.name)
        self.assertEqual(
            seen["pseudonyms"].sheet(BOUND, "x"), cell_exports.project_pseudonyms(self.project).sheet(BOUND, "x")
        )
        self.assertNotIn("合成の売上ブック", self.out.getvalue() + self.err.getvalue())

    def request(self, *args, review=None):
        with patch.object(gas, "review", side_effect=review):
            code = read.main(["request", "gas", "--project", self.project.name, *args])
        return code, self.history()

    def confirm(self, disclosure="limited"):
        def review(project, sid, pseudonyms, full_books=None, **_):
            # The preview choice is one-time; nothing stored gates it.
            return gas.prepare(project, sid, disclosure, pseudonyms, full_books)

        return review

    def test_nested_release_and_archive_are_private_and_attested(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": CODE, "lib/sub/Util.gs": "function util() {}"})
        code, store = self.request("--id", BOUND, review=self.confirm())
        self.assertEqual(code, 0, self.err.getvalue())
        active = gas.verify(self.project, BOUND, cell_exports.project_pseudonyms(self.project))
        retained = gas.private_root(self.project) / "archive" / active.name
        for root in (active, retained):
            self.assertTrue(gas.verify_release_acl((root, *root.rglob("*"))))
            self.assertEqual((root / "lib/sub/Util.gs").read_bytes(), b"function util() {}")
        (attempt,) = store.db.execute("SELECT attempt_id FROM publication_intents").fetchone()
        receipt = store.publication_receipt(attempt)
        self.assertEqual(receipt[-1], "CONFIRMED")
        self.assertEqual(receipt[3], gas_records.gas_receipt(active))
        self.assertEqual((self.project / receipt[2]).resolve(), active.resolve())

    def test_gas_reader_publish_shares_release_but_not_private_copies(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": CODE, "lib/sub/Util.gs": "function util() {}"})
        reader_name = "*S-1-5-11" if os.name == "nt" else gas_reader_name()
        with patch.dict(os.environ, {"SPSHEET_GAS_READER": reader_name}):
            code, _store = self.request("--id", BOUND, review=self.confirm())
            self.assertEqual(code, 0, self.err.getvalue())
            active = gas.verify(self.project, BOUND, cell_exports.project_pseudonyms(self.project))
            base = self.project.absolute() / "sources"
            parent = base / active.parent.parent.name
            shared = (base, parent, parent / "releases", active, *active.rglob("*"))
            self.assertTrue(gas.verify_release_acl(shared))
            if os.name != "nt":
                self.assertEqual(active.stat().st_mode & 0o777, 0o750)
                self.assertEqual((active / "Code.gs").stat().st_mode & 0o777, 0o640)
            retained = gas.private_root(self.project) / "archive" / active.name
            # The private archive copy keeps the strict owner-only check even with the reader set.
            self.assertTrue(gas.verify_release_acl((retained, *retained.rglob("*"))))
            if os.name != "nt":
                self.assertEqual(retained.stat().st_mode & 0o777, 0o700)
                self.assertEqual((retained / "Code.gs").stat().st_mode & 0o777, 0o600)
        # Without the setting, the same shared tree no longer passes the strict check.
        self.assertFalse(gas.verify_release_acl(shared))

    def test_reader_change_or_removal_stops_before_grant(self):
        bundle, pseudonyms = self._publish_bundle()
        name = "*S-1-5-11" if os.name == "nt" else gas_reader_name()
        with patch.dict(os.environ, {"SPSHEET_GAS_READER": name}):
            first = gas.publish(self.project, bundle, pseudonyms, publisher=lambda p, d, expose: expose())
            with patch.object(gas, "_grant_gas_reader") as grant:
                for replacement in ("*S-1-5-32-545", None):
                    if replacement:
                        if os.name != "nt":
                            continue
                        os.environ["SPSHEET_GAS_READER"] = replacement
                    else:
                        del os.environ["SPSHEET_GAS_READER"]
                    with self.assertRaises(gas.PublicationRejected) as caught:
                        gas.publish(self.project, bundle, pseudonyms, publisher=self.fail)
                    self.assertEqual(caught.exception.reason, "gas_release_acl")
                    grant.assert_not_called()
            os.environ["SPSHEET_GAS_READER"] = name
            self.assertTrue(gas.verify_release_acl((first, *first.rglob("*"))))

    @unittest.skipUnless(os.name == "nt", "Windows ACL")
    def test_reader_timeout_and_missing_grant_stop_publication(self):
        bundle, pseudonyms = self._publish_bundle()
        with patch.dict(os.environ, {"SPSHEET_GAS_READER": "*S-1-5-11"}):
            for effect in (gas.subprocess.TimeoutExpired("icacls", 60), SimpleNamespace(returncode=0)):
                with (
                    patch.object(gas.subprocess, "run", side_effect=[effect] * 3),
                    self.assertRaises(gas.PublicationRejected) as caught,
                ):
                    gas.publish(self.project, bundle, pseudonyms, publisher=self.fail)
                self.assertEqual(caught.exception.reason, "gas_release_acl")

    def test_gas_reader_empty_or_unknown_stops_publish_before_sharing(self):
        bundle, pseudonyms = self._publish_bundle()
        unknown = "no-such-account-spsheet-xyz" if os.name == "nt" else "no-such-group-spsheet-xyz"
        exposed = []

        def publisher(_final, _digest, expose):
            exposed.append(True)
            expose()

        for value in ("", unknown):
            with self.subTest(value=value), patch.dict(os.environ, {"SPSHEET_GAS_READER": value}):
                with self.assertRaises(gas.PublicationRejected) as caught:
                    gas.publish(self.project, bundle, pseudonyms, publisher=publisher)
                self.assertEqual(caught.exception.reason, "gas_release_acl")
                self.assertIn("SPSHEET_GAS_READER", str(caught.exception))
        self.assertFalse(exposed)
        self.assertFalse((self.project.absolute() / "sources").exists())

    def _publish_bundle(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": "function f() { return 1; }\n"})
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        return gas.prepare(self.project, BOUND, "limited", pseudonyms), pseudonyms

    def test_readonly_gas_registration_lookup_creates_nothing(self):
        import sqlite3
        from contextlib import closing

        with tempfile.TemporaryDirectory() as temporary:
            missing_home = Path(temporary) / "no-home"
            with patch.object(access, "home", return_value=missing_home):
                with self.assertRaises(ValueError):
                    cell_exports.gas_project_id(self.project, create=False)
                with self.assertRaises(ValueError):
                    gas.existing_folder(self.project, BOUND)
            self.assertFalse(missing_home.exists())
            home = Path(temporary) / "home"
            home.mkdir()
            registry = home / "releases.sqlite"
            with closing(sqlite3.connect(registry)):
                pass
            with patch.object(access, "home", return_value=home):
                with self.assertRaises(ValueError):
                    cell_exports.gas_project_id(self.project, create=False)
            with closing(sqlite3.connect(registry)) as db:
                self.assertIsNone(
                    db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gas_projects'").fetchone()
                )
            registry.write_bytes(b"not a database")
            with patch.object(access, "home", return_value=home):
                with self.assertRaises(ValueError):
                    cell_exports.gas_project_id(self.project, create=False)

    def test_failed_publish_before_visibility_leaves_no_generation_or_archive(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": "function f() { return 1; }\n"})
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        bundle = gas.prepare(self.project, BOUND, "limited", pseudonyms)

        def reject(path, digest, expose):
            raise RuntimeError("synthetic fence failure")

        with self.assertRaises(gas.PublicationRejected):
            gas.publish(self.project, bundle, pseudonyms, publisher=reject)
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        releases = self.project / "sources" / label / "releases"
        self.assertEqual(list(releases.iterdir()), [])
        archive = gas.private_root(self.project) / "archive"
        self.assertEqual(list(archive.iterdir()), [])
        staging = gas.private_root(self.project) / "release-staging"
        self.assertEqual(list(staging.iterdir()), [])

    def test_publish_failure_after_exposure_preserves_generation_and_archive(self):
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": "function f() { return 1; }\n"})
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        bundle = gas.prepare(self.project, BOUND, "limited", pseudonyms)

        def expose_then_fail(path, digest, expose):
            expose()
            raise RuntimeError("synthetic failure after exposure")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_fail)
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        releases = list((self.project / "sources" / label / "releases").iterdir())
        self.assertEqual(len(releases), 1)
        archive = gas.private_root(self.project) / "archive"
        self.assertEqual([path.name for path in archive.iterdir()], [releases[0].name])
        self.assertEqual((releases[0] / "Code.gs").read_bytes(), (archive / releases[0].name / "Code.gs").read_bytes())

    def test_publish_exposure_rename_failure_preserves_stage_and_archive(self):
        bundle, pseudonyms = self._publish_bundle()

        def publisher(path, digest, expose):
            with patch.object(Path, "rename", side_effect=OSError("synthetic rename failure")):
                expose()

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=publisher)
        staging = gas.private_root(self.project) / "release-staging"
        archive = gas.private_root(self.project) / "archive"
        self.assertEqual(len(list(staging.iterdir())), 1)
        self.assertEqual(len(list(archive.iterdir())), 1)

    def test_publish_loss_after_exposure_preserves_archive(self):
        bundle, pseudonyms = self._publish_bundle()

        def publisher(path, digest, expose):
            expose()
            shutil.rmtree(path)
            raise RuntimeError("synthetic failure after loss")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=publisher)
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        self.assertEqual(list((self.project / "sources" / label / "releases").iterdir()), [])
        archive = gas.private_root(self.project) / "archive"
        copies = list(archive.iterdir())
        self.assertEqual(len(copies), 1)
        self.assertTrue((copies[0] / "Code.gs").is_file())

    def test_second_publish_recovers_exposed_unconfirmed_generation(self):
        bundle, pseudonyms = self._publish_bundle()
        label = pseudonyms.spreadsheet(BOUND)[1:-1]

        def expose_then_fail(path, digest, expose):
            expose()
            raise RuntimeError("synthetic failure after exposure")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_fail)
        releases = self.project / "sources" / label / "releases"
        exposed = next(releases.iterdir())
        exposed_bytes = (exposed / "Code.gs").read_bytes()
        [(release_id, _path, digest, state)] = gas_records.unresolved_gas_generations(self.project, label)
        self.assertEqual((release_id, state), (exposed.name, "READY"))
        gas_records.gas_release(
            self.project, label, release_id, exposed, digest, "VISIBLE_UNCONFIRMED", expected="READY"
        )
        current = gas.publish(self.project, bundle, pseudonyms, publisher=lambda path, digest, expose: expose())
        self.assertNotEqual(current, exposed)
        # The exposed folder was confirmed, never deleted, and superseded.
        self.assertEqual((exposed / "Code.gs").read_bytes(), exposed_bytes)
        with gas_records._registry() as db:
            states = dict(db.execute("SELECT release_id,state FROM gas_release_generations").fetchall())
        self.assertEqual(states, {exposed.name: "PUBLISHED", current.name: "PUBLISHED"})
        active = gas_records.active_gas_release(self.project, label)
        self.assertEqual(active[0].name, current.name)
        archive = gas.private_root(self.project) / "archive"
        self.assertTrue((archive / exposed.name / "Code.gs").is_file())

    def test_second_publish_discards_generation_whose_folder_was_lost(self):
        bundle, pseudonyms = self._publish_bundle()
        label = pseudonyms.spreadsheet(BOUND)[1:-1]

        def expose_then_lose(path, digest, expose):
            expose()
            shutil.rmtree(path)
            raise RuntimeError("synthetic failure after loss")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_lose)
        lost_id = next((gas.private_root(self.project) / "archive").iterdir()).name
        current = gas.publish(self.project, bundle, pseudonyms, publisher=lambda path, digest, expose: expose())
        self.assertEqual(current.name, next((self.project / "sources" / label / "releases").iterdir()).name)
        self.assertEqual(gas_records.unresolved_gas_generations(self.project, label), [])
        self.assertIsNone(gas_records.gas_receipt(self.project / "sources" / label / "releases" / lost_id))
        self.assertTrue((gas.private_root(self.project) / "archive" / lost_id / "Code.gs").is_file())

    def test_unverifiable_exposed_generation_still_blocks_and_keeps_folder(self):
        bundle, pseudonyms = self._publish_bundle()
        label = pseudonyms.spreadsheet(BOUND)[1:-1]

        def expose_then_fail(path, digest, expose):
            expose()
            raise RuntimeError("synthetic failure after exposure")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_fail)
        releases = self.project / "sources" / label / "releases"
        exposed = next(releases.iterdir())
        (exposed / "Code.gs").write_bytes(b"tampered synthetic\n")
        with self.assertRaises(gas.PublicationRejected) as failure:
            gas.publish(self.project, bundle, pseudonyms, publisher=lambda path, digest, expose: expose())
        self.assertEqual(failure.exception.reason, "gas_release_mismatch")
        self.assertIn(exposed.name, str(failure.exception))
        self.assertEqual((exposed / "Code.gs").read_bytes(), b"tampered synthetic\n")
        self.assertEqual([path.name for path in releases.iterdir()], [exposed.name])

    def _first_active_then_exposed(self):
        bundle, pseudonyms = self._publish_bundle()
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        first = gas.publish(self.project, bundle, pseudonyms, publisher=lambda path, digest, expose: expose())

        def expose_then_fail(path, digest, expose):
            expose()
            raise RuntimeError("synthetic failure after exposure")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_fail)
        releases = self.project / "sources" / label / "releases"
        exposed = next(path for path in releases.iterdir() if path.name != first.name)
        return bundle, pseudonyms, label, first, exposed

    def test_second_publish_blocks_when_retained_copy_missing_and_keeps_active(self):
        bundle, _pseudonyms, label, first, exposed = self._first_active_then_exposed()
        exposed_bytes = (exposed / "Code.gs").read_bytes()
        shutil.rmtree(gas.private_root(self.project) / "archive" / exposed.name)
        with self.assertRaises(gas.PublicationRejected) as failure:
            gas.publish(self.project, bundle, _pseudonyms, publisher=lambda path, digest, expose: expose())
        self.assertEqual(failure.exception.reason, "gas_release_mismatch")
        self.assertIn(exposed.name, str(failure.exception))
        self.assertEqual((exposed / "Code.gs").read_bytes(), exposed_bytes)
        releases = self.project / "sources" / label / "releases"
        self.assertEqual({path.name for path in releases.iterdir()}, {first.name, exposed.name})
        self.assertEqual(gas_records.active_gas_release(self.project, label)[0].name, first.name)
        unresolved = gas_records.unresolved_gas_generations(self.project, label)
        self.assertEqual([(row[0], row[3]) for row in unresolved], [(exposed.name, "READY")])

    def test_second_publish_blocks_when_retained_copy_mismatches_and_keeps_active(self):
        bundle, pseudonyms, label, first, exposed = self._first_active_then_exposed()
        retained = gas.private_root(self.project) / "archive" / exposed.name
        (retained / "Code.gs").write_bytes(b"tampered synthetic\n")
        with self.assertRaises(gas.PublicationRejected) as failure:
            gas.publish(self.project, bundle, pseudonyms, publisher=lambda path, digest, expose: expose())
        self.assertEqual(failure.exception.reason, "gas_release_mismatch")
        self.assertIn(exposed.name, str(failure.exception))
        releases = self.project / "sources" / label / "releases"
        self.assertEqual({path.name for path in releases.iterdir()}, {first.name, exposed.name})
        self.assertEqual(gas_records.active_gas_release(self.project, label)[0].name, first.name)

    def _receipt_fixture(self, generation_digest=None, *, damage_originals=False, drop_generation=False):
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        sequence = getattr(self, "_fixture_sequence", 0) + 1
        self._fixture_sequence = sequence
        release_id = f"rel-{sequence:032x}"
        folder = self.project / "sources" / label / "releases" / release_id
        folder.mkdir(parents=True)
        digest = "a" * 64
        originals = {"Code.gs": "c" * 64}
        gas_records.gas_receipt(folder, digest, originals, [MASTER])
        with gas_records._registry() as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS gas_release_generations (
                project TEXT NOT NULL, label TEXT NOT NULL, release_id TEXT NOT NULL,
                path TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY(project,label,release_id))""")
            db.execute(
                "INSERT INTO gas_release_generations VALUES (?,?,?,?,?,?)",
                (
                    gas_records.gas_project_id(self.project),
                    label,
                    release_id,
                    (Path("sources") / label / "releases" / release_id).as_posix(),
                    generation_digest or digest,
                    "READY",
                ),
            )
        if drop_generation:
            with gas_records._registry() as db, db:
                db.execute("DELETE FROM gas_release_generations WHERE release_id=?", (release_id,))
        if damage_originals:
            with gas_records._registry() as db, db:
                db.execute("UPDATE gas_originals SET files='not json' WHERE path=?", (release_id,))
        with gas_records._registry() as db:
            recorded = db.execute("SELECT files FROM gas_originals WHERE path=?", (release_id,)).fetchone()[0]
        with gas_records._registry() as db, db:
            db.execute("DELETE FROM gas_releases WHERE path=?", (release_id,))
        return folder, release_id, digest, originals, recorded

    def test_ensure_gas_receipt_preserves_originals_for_confirmed_generation(self):
        folder, _release_id, digest, originals, recorded = self._receipt_fixture()
        self.assertTrue(gas_records.ensure_gas_receipt(folder, digest))
        self.assertEqual(gas_records.gas_receipt(folder), digest)
        self.assertEqual(gas_records.gas_originals_and_books(folder), (originals, [MASTER]))
        with gas_records._registry() as db:
            self.assertEqual(
                db.execute("SELECT files FROM gas_originals WHERE path=?", (folder.name,)).fetchone()[0], recorded
            )

    def test_ensure_gas_receipt_refuses_unconfirmed_originals_without_overwriting(self):
        for label, kwargs in (
            ("generation digest mismatch", {"generation_digest": "b" * 64}),
            ("no generation", {"drop_generation": True}),
            ("damaged record", {"damage_originals": True}),
        ):
            with self.subTest(label=label):
                folder, _release_id, digest, _originals, recorded = self._receipt_fixture(**kwargs)
                self.assertFalse(gas_records.ensure_gas_receipt(folder, digest))
                self.assertIsNone(gas_records.gas_receipt(folder))
                with gas_records._registry() as db:
                    self.assertEqual(
                        db.execute("SELECT files FROM gas_originals WHERE path=?", (folder.name,)).fetchone()[0],
                        recorded,
                    )

    def test_ensure_gas_receipt_without_originals_completes_receipt(self):
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        folder = self.project / "sources" / label / "releases" / ("rel-" + "cd" * 16)
        folder.mkdir(parents=True)
        digest = "a" * 64
        self.assertTrue(gas_records.ensure_gas_receipt(folder, digest))
        self.assertEqual(gas_records.gas_receipt(folder), digest)
        self.assertIsNone(gas_records.gas_originals(folder))

    def _history_pending_after_releases_published(self):
        """A published generation whose history completion never landed.

        Models the crash window after the releases registry activated the
        generation but before the history ledger committed: the intent the
        share recorded is still PENDING under a VISIBLE_UNCONFIRMED attempt,
        while the generation, receipt and tree all match.
        """
        folder = gas.ensure_folder(self.project, BOUND, "合成")
        self.place(folder, {"Code.gs": "function f() { return 1; }\n"})
        code, store = self.request("--id", BOUND, review=self.confirm())
        self.assertEqual(code, 0, self.err.getvalue())
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        active = gas.verify(self.project, BOUND, pseudonyms)
        (attempt,) = store.db.execute("SELECT attempt_id FROM publication_intents WHERE scope='gas'").fetchone()
        with store.db:
            store.db.execute(
                "UPDATE attempts SET state='VISIBLE_UNCONFIRMED',effect='possibly_visible' WHERE attempt_id=?",
                (attempt,),
            )
            store.db.execute("UPDATE publication_intents SET state='PENDING' WHERE attempt_id=?", (attempt,))
        return store, pseudonyms, active, attempt

    def test_writable_verify_settles_history_pending_for_published_generation(self):
        store, pseudonyms, active, attempt = self._history_pending_after_releases_published()
        # The read-only path discloses nothing and writes nothing.
        with self.assertRaises(gas.VerifyFailed) as failure:
            gas.verified_contents(self.project, BOUND, pseudonyms)
        self.assertEqual(failure.exception.reason, "gas_history_unconfirmed")
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(attempt)[6], "VISIBLE_UNCONFIRMED")
        # The writable path settles only this recorded intent and then verifies.
        verified, raw, _files = gas.verified_contents(self.project, BOUND, pseudonyms, store=store)
        self.assertEqual(verified, active)
        self.assertEqual(json.loads(raw)["release_id"], active.name)
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")
        self.assertEqual(store.attempt(attempt)[6], "PUBLISHED")
        self.assertEqual(store.attempt(attempt)[9], "published")

    def test_writable_verify_does_not_settle_history_when_tree_mismatches(self):
        store, pseudonyms, active, attempt = self._history_pending_after_releases_published()
        (active / "Code.gs").write_bytes(b"tampered synthetic\n")
        with self.assertRaises(ValueError):
            gas.verified_contents(self.project, BOUND, pseudonyms, store=store)
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(attempt)[6], "VISIBLE_UNCONFIRMED")

    def _publish_again_with_store(self, store):
        bundle, pseudonyms = self._publish_bundle()

        def publisher(_path, _digest, expose):
            expose()

        publisher.store = store
        return gas.publish(self.project, bundle, pseudonyms, publisher=publisher)

    def test_a_generation_that_cannot_be_examined_is_not_dropped(self):
        store, _pseudonyms, _active, attempt = self._history_pending_after_releases_published()
        with gas_records._registry() as db, db:
            db.execute("UPDATE gas_release_generations SET state='READY'")
        with patch.object(gas.projects, "missing", side_effect=PermissionError):
            with self.assertRaises(gas.PublicationRejected):
                self._publish_again_with_store(store)
        with gas_records._registry() as db:
            self.assertEqual(db.execute("SELECT state FROM gas_release_generations").fetchall(), [("READY",)])
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")

    def test_second_publish_settles_history_of_active_generation(self):
        store, pseudonyms, active, attempt = self._history_pending_after_releases_published()
        current = self._publish_again_with_store(store)
        self.assertNotEqual(current.name, active.name)
        self.assertEqual(store.publication_receipt(attempt)[-1], "CONFIRMED")
        self.assertEqual(store.attempt(attempt)[6], "PUBLISHED")
        self.assertEqual(store.attempt(attempt)[9], "published")

    def test_second_publish_does_not_settle_active_history_when_receipt_mismatches(self):
        store, pseudonyms, active, attempt = self._history_pending_after_releases_published()
        with gas_records._registry() as db, db:
            changed = db.execute("UPDATE gas_releases SET digest=? WHERE path=?", ("0" * 64, active.name)).rowcount
        self.assertEqual(changed, 1)
        # A receipt contradiction leaves the old intent unsettled, but the
        # share being started is not blocked by this best-effort scan.
        current = self._publish_again_with_store(store)
        self.assertNotEqual(current.name, active.name)
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(attempt)[6], "VISIBLE_UNCONFIRMED")

    def test_second_publish_does_not_settle_active_history_with_duplicate_rows(self):
        store, pseudonyms, active, attempt = self._history_pending_after_releases_published()
        duplicate_attempt = store.create_attempt(BOUND, "read")
        row = store.db.execute(
            "SELECT project_id,project,scope,locator,digest,basis,state FROM publication_intents WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        with store.db:
            store.db.execute(
                "INSERT INTO publication_intents VALUES (?,?,?,?,?,?,?,?)", (duplicate_attempt, *row[:6], "CONFIRMED")
            )
            store.db.execute(
                "UPDATE attempts SET state='PUBLISHED',effect='published' WHERE attempt_id=?", (duplicate_attempt,)
            )
        current = self._publish_again_with_store(store)
        self.assertNotEqual(current.name, active.name)
        self.assertEqual(store.publication_receipt(attempt)[-1], "PENDING")
        self.assertEqual(store.publication_receipt(duplicate_attempt)[-1], "CONFIRMED")
        self.assertEqual(store.attempt(attempt)[6], "VISIBLE_UNCONFIRMED")

    def test_second_publish_settles_history_of_recovered_generation(self):
        from spsheet_get.publication import Publication

        bundle, pseudonyms = self._publish_bundle()
        store = self.history()
        first_attempt = store.create_attempt(BOUND, "read")
        first_gate = Publication(store, first_attempt, self.project, "gas")
        first_gate.check = lambda: None

        def expose_then_fail(path, digest, expose):
            first_gate(path, digest, expose)
            raise RuntimeError("synthetic failure after exposure")

        with self.assertRaises(gas.PublicationUncertain):
            gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_fail)
        # The first share recorded its intent and exposed the folder, but the
        # generation stayed READY and the history intent stayed PENDING.
        self.assertEqual(store.publication_receipt(first_attempt)[-1], "PENDING")
        self.assertEqual(store.attempt(first_attempt)[6], "VISIBLE_UNCONFIRMED")
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        [(first_id, _path, _digest, first_state)] = gas_records.unresolved_gas_generations(self.project, label)
        self.assertEqual(first_state, "READY")

        second_attempt = store.create_attempt(BOUND, "read")
        second_gate = Publication(store, second_attempt, self.project, "gas")
        second_gate.check = lambda: None
        current = gas.publish(self.project, bundle, pseudonyms, publisher=second_gate)
        self.assertNotEqual(current.name, first_id)
        # Recovering the first generation in the registry also completed its
        # recorded history intent; the second share's own intent is untouched
        # because its completion recording never ran in this direct publish.
        self.assertEqual(store.publication_receipt(first_attempt)[-1], "CONFIRMED")
        self.assertEqual(store.attempt(first_attempt)[6], "PUBLISHED")
        self.assertEqual(store.publication_receipt(second_attempt)[-1], "PENDING")
        with gas_records._registry() as db:
            states = dict(db.execute("SELECT release_id,state FROM gas_release_generations").fetchall())
        self.assertEqual(states, {first_id: "PUBLISHED", current.name: "PUBLISHED"})
        self.assertEqual(gas_records.active_gas_release(self.project, label)[0].name, current.name)

    def test_second_publish_closes_only_a_never_visible_lost_generation(self):
        from spsheet_get.publication import Publication

        bundle, pseudonyms = self._publish_bundle()
        label = pseudonyms.spreadsheet(BOUND)[1:-1]
        for recorded, state, receipt in (
            ("READY", ("ABORTED_PRE_SEND", "none"), "ABORTED"),
            ("VISIBLE_UNCONFIRMED", ("VISIBLE_UNCONFIRMED", "possibly_visible"), "PENDING"),
        ):
            with self.subTest(recorded=recorded):
                store = self.history()
                attempt = store.create_attempt(BOUND, "read")
                gate = Publication(store, attempt, self.project, "gas")
                gate.check = lambda: None

                def expose_then_lose(path, digest, expose):
                    gate(path, digest, expose)
                    if recorded != "READY":
                        gas_records.gas_release(
                            self.project, label, path.name, path, digest, recorded, expected="READY"
                        )
                    shutil.rmtree(path)
                    raise RuntimeError("synthetic failure after loss")

                with self.assertRaises(gas.PublicationUncertain):
                    gas.publish(self.project, bundle, pseudonyms, publisher=expose_then_lose)

                def share(path, digest, expose):
                    expose()

                share.store = store
                if recorded == "READY":
                    # While the ledger cannot be written, the evidence stays for the next share.
                    with patch.object(gas, "_settle_gas_history_intent", return_value=None):
                        gas.publish(self.project, bundle, pseudonyms, publisher=share)
                    self.assertEqual(len(gas_records.unresolved_gas_generations(self.project, label)), 1)
                gas.publish(self.project, bundle, pseudonyms, publisher=share)
                self.assertEqual(gas_records.unresolved_gas_generations(self.project, label), [])
                self.assertEqual(
                    store.db.execute("SELECT state,effect FROM attempts WHERE attempt_id=?", (attempt,)).fetchone(),
                    state,
                )
                self.assertEqual(store.publication_receipt(attempt)[-1], receipt)

    def test_publish_staging_collision_keeps_the_existing_folder(self):
        bundle, pseudonyms = self._publish_bundle()
        real_mkdir = Path.mkdir

        def colliding(self_path, mode=0o777, parents=False, exist_ok=False):
            if self_path.parent.name == "release-staging" and not exist_ok:
                real_mkdir(self_path, mode=mode, parents=parents, exist_ok=True)
                raise FileExistsError("synthetic collision")
            return real_mkdir(self_path, mode=mode, parents=parents, exist_ok=exist_ok)

        with patch.object(Path, "mkdir", colliding):
            with self.assertRaises(gas.PublicationRejected):
                gas.publish(
                    self.project,
                    bundle,
                    pseudonyms,
                    publisher=lambda path, digest, expose: (_ for _ in ()).throw(AssertionError()),
                )
        staging = gas.private_root(self.project) / "release-staging"
        self.assertEqual(len(list(staging.iterdir())), 1)

    def test_publish_retained_collision_keeps_existing_folder_and_removes_only_own_stage(self):
        bundle, pseudonyms = self._publish_bundle()
        real_mkdir = Path.mkdir

        def colliding(self_path, mode=0o777, parents=False, exist_ok=False):
            if self_path.parent.name == "archive" and not exist_ok:
                real_mkdir(self_path, mode=mode, parents=parents, exist_ok=True)
                raise FileExistsError("synthetic collision")
            return real_mkdir(self_path, mode=mode, parents=parents, exist_ok=exist_ok)

        with patch.object(Path, "mkdir", colliding):
            with self.assertRaises(gas.PublicationRejected):
                gas.publish(
                    self.project,
                    bundle,
                    pseudonyms,
                    publisher=lambda path, digest, expose: (_ for _ in ()).throw(AssertionError()),
                )
        archive = gas.private_root(self.project) / "archive"
        self.assertEqual(len(list(archive.iterdir())), 1)
        staging = gas.private_root(self.project) / "release-staging"
        self.assertEqual(list(staging.iterdir()), [])

    def test_confirmed_sources_are_shared_and_replaced_on_reimport(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(
            folder,
            {
                "Code.gs": CODE,
                "index.html": HTML,
                "appsscript.json": MANIFEST,
                ".clasp.json": "{}",
                ".clasprc.json": "{}",
                "keys/secret.txt": SLACK,
                "Broken.gs": "function (",
                "lib/Util.gs": "function util() {}",
            },
        )
        code, _ = self.request("--id", BOUND, review=self.confirm())
        self.assertEqual(code, 0, self.err.getvalue())
        label = cell_exports.project_pseudonyms(self.project).spreadsheet(BOUND)[1:-1]
        shared = gas.verify(self.project, BOUND, cell_exports.project_pseudonyms(self.project))
        self.assertEqual(
            {p.relative_to(shared).as_posix() for p in shared.rglob("*") if p.is_file()},
            {"Code.gs", "index.html", "appsscript.json", "lib/Util.gs", "manifest.json"},
        )
        everything = "".join(p.read_text(encoding="utf-8") for p in shared.rglob("*") if p.is_file())
        everything += self.out.getvalue() + self.err.getvalue()
        for value in CANARIES + TEXT + (".clasp.json", ".clasprc.json", "secret.txt"):
            self.assertNotIn(value, everything)
        manifest = json.loads((shared / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["binding"], "container")
        self.assertEqual(manifest["skipped_files"], 4)
        self.assertNotIn("Broken.gs", everything)
        self.assertEqual({f["status"] for f in manifest["files"]}, {"shared"})
        self.assertTrue(any(r["api"] == "getSheetByName" and not r["resolved"] for r in manifest["references"]))
        self.assertIn(f"sources/{label}/releases/", self.out.getvalue())
        previous = shared
        previous_bytes = {
            p.relative_to(previous).as_posix(): p.read_bytes() for p in previous.rglob("*") if p.is_file()
        }
        # Re-import creates a new immutable generation and leaves the old release intact.
        (folder / "gas" / "index.html").unlink()
        self.assertEqual(self.request("--id", BOUND, review=self.confirm())[0], 0)
        current = gas.verify(self.project, BOUND, cell_exports.project_pseudonyms(self.project))
        self.assertNotEqual(previous, current)
        self.assertTrue((previous / "index.html").exists())
        self.assertEqual(
            {p.relative_to(previous).as_posix(): p.read_bytes() for p in previous.rglob("*") if p.is_file()},
            previous_bytes,
        )
        self.assertFalse((current / "index.html").exists())
        self.assertIn(
            cell_exports.project_pseudonyms(self.project).sheet(BOUND, "売上明細"),
            (current / "Code.gs").read_text(encoding="utf-8"),
        )

    def test_source_limits_before_loading_contents(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"a/b/C.gs": "1234", "a/b/c/D.gs": "deep", "Large.gs": "12345"})
        with patch.object(gas_redact, "LIMIT", 4):
            files, skipped, _ = gas.read_sources(folder)
        self.assertEqual(files, {"a/b/C.gs": "1234"})
        self.assertEqual({name for name, _ in skipped}, {"a/b/c", "Large.gs"})

    def test_identity_survives_rename_but_not_recreation(self):
        names = cell_exports.project_pseudonyms(self.project)

        def snapshot(title, sid, rid):
            data = {
                "spreadsheet_id": BOUND,
                "sheets": [{"sheet_id": sid, "name": title}],
                "named_ranges": [{"name": title, "namedRangeId": rid}],
            }
            book = limited({"spreadsheets": [data]}, (), names)["spreadsheets"][0]
            cell_exports.save_index(self.project, names)
            return book["sheets"][0]["name"], book["named_ranges"][0]["name"]

        first = snapshot("Orders", 0, "range-a")
        self.assertEqual(first, snapshot("Invoices", 0, "range-a"))
        current = cell_exports.project_pseudonyms(self.project)
        self.assertIsNone(current.resolve(BOUND, "sheet", "Orders"))
        self.assertNotIn("Invoices", str(current.index))
        code = """const ss = SpreadsheetApp.getActiveSpreadsheet();
ss.getSheetByName("INVOICES").getRange("A1").setFormula("=SUM(Invoices)");
ss.getRangeByName("invoices");"""
        result = gas_redact.process({"Code.gs": code}, gas_redact.Context(current, "limited", BOUND))[0]
        self.assertIn(first[0], result.text)
        self.assertIn("=SUM(" + first[1] + ")", result.text)
        self.assertIn(first[1], {r["target"] for r in result.references})
        second = snapshot("Invoices", 7, "range-b")
        for old, new in zip(first, second):
            self.assertNotEqual(old, new)

    def test_normalized_collisions_are_not_identities(self):
        names = Pseudonyms(b"k" * 32)
        names.remember(
            BOUND,
            {
                "sheets": [{"name": "Straße", "sheet_id": 0}, {"name": "Strasse", "sheet_id": 1}],
                "named_ranges": [{"name": "Rate", "namedRangeId": "a"}, {"name": "RATE", "namedRangeId": "b"}],
            },
        )
        self.assertNotEqual(names.sheet(BOUND, "Straße"), names.sheet(BOUND, "Strasse"))
        self.assertNotEqual(names.named_range(BOUND, "Rate"), names.named_range(BOUND, "RATE"))
        code = """const ss = SpreadsheetApp.getActiveSpreadsheet();
ss.getSheetByName("STRASSE"); ss.getRangeByName("rate");"""
        result = gas_redact.process({"Code.gs": code}, gas_redact.Context(names, "limited", BOUND))[0]
        refs = [r for r in result.references if r["target"]]
        self.assertEqual(len(refs), 2)
        for ref in refs:
            self.assertFalse(ref["resolved"])
            self.assertTrue(ref["target"].startswith("〈未解決"))
        names.remember(BOUND, {"sheets": [{"name": "Rate"}, {"name": "RATE"}]})
        self.assertNotEqual(names.sheet(BOUND, "Rate"), names.sheet(BOUND, "RATE"))
        self.assertIsNone(names.resolve(BOUND, "sheet", "rate"))

    def test_formula_dependencies_do_not_select_the_last_normalized_match(self):
        from spsheet_get import formula

        names = formula.workbook_names(
            {
                "sheets": [{"properties": {"title": "First"}}, {"properties": {"title": "Second", "sheetId": 1}}],
                "namedRanges": [{"name": "Rate", "range": {}}, {"name": "RATE", "range": {"sheetId": 1}}],
            }
        )
        self.assertEqual(formula.dependencies("=Rate", names)["sheets"], ["First"])
        self.assertEqual(formula.dependencies("=RATE", names)["sheets"], ["Second"])
        unresolved = formula.dependencies("=rate", names)
        self.assertEqual(unresolved["sheets"], [])
        self.assertIn("UNRESOLVED_NAME", unresolved["dynamic_references"])

    def test_verification_uses_private_receipt_and_exact_file_set(self):
        import hashlib

        def rejected(reason):
            with redirect_stdout(io.StringIO()) as output:
                code, store = self.request("--id", BOUND, "--verify", "--result-format=json", review=AssertionError)
            result = json.loads(output.getvalue())
            self.assertEqual((code, result["status"], result["reason"]), (1, "rejected", reason))
            self.assertNotIn("public_artifact_ref", result)
            attempt_id = store.find_attempt(result["request_ref"])[0]
            self.assertEqual(store.attempt_reason(attempt_id), reason)

        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"lib/Code.gs": CODE})
        names = cell_exports.project_pseudonyms(self.project)
        with self.assertRaises(gas.VerifyFailed) as missing:
            gas.verify(self.project, BOUND, names)
        self.assertEqual(missing.exception.reason, "gas_release_missing")
        self.assertEqual(self.request("--id", BOUND, review=self.confirm())[0], 0)
        shared = gas.verify(self.project, BOUND, names)
        self.assertEqual(self.request("--id", BOUND, "--verify", review=AssertionError)[0], 0)
        with cell_exports._registry() as db:
            receipt = db.execute("SELECT path,digest FROM gas_releases").fetchone()
            with db:
                db.execute("DELETE FROM gas_releases")
            rejected("gas_receipt_missing")
            with db:
                db.execute("INSERT INTO gas_releases VALUES (?,?)", (receipt[0], "0" * 64))
            rejected("gas_release_mismatch")
            with db:
                db.execute("UPDATE gas_releases SET digest=?", (receipt[1],))
        self.assertEqual(gas.verify(self.project, BOUND, names), shared)
        extra = shared / "extra.gs"
        # Isolate the ACL gate from the file-set and digest checks regardless of umask.
        extra.touch(mode=0o600)
        if os.name != "nt":
            extra.chmod(0o644)
            rejected("gas_release_acl")
            extra.chmod(0o600)
        rejected("gas_release_mismatch")
        extra.unlink()
        source = shared / "lib/Code.gs"
        moved = source.rename(self.folder / "saved.gs")
        rejected("gas_release_mismatch")
        moved.rename(source)
        source.write_bytes(b"changed")
        rejected("gas_release_mismatch")
        manifest = shared / "manifest.json"
        data = json.loads(manifest.read_bytes())
        data["files"][0]["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(data), encoding="utf-8")
        rejected("gas_release_mismatch")
        self.assertEqual(source.read_bytes(), b"changed")

    def test_failed_preview_and_failed_publication_are_not_declines(self):
        folder = gas.ensure_folder(self.project, BOUND)
        self.place(folder, {"Code.gs": CODE})
        for stage, reason in (("review", "review_ui"), ("publish", "gas_release_acl")):
            with (
                self.subTest(stage=stage),
                patch("spsheet_core.task_shell.TaskReviewShell"),
                patch.object(gas, "GasReview") as screen,
                patch.object(gas, "verify_release_acl", return_value=False),
                redirect_stdout(io.StringIO()) as output,
            ):
                # A failed, closed preview has neither a usable bundle nor consent.
                screen.return_value.result = screen.return_value.bundle = (
                    gas.prepare(self.project, BOUND, "limited", cell_exports.project_pseudonyms(self.project))
                    if stage == "publish"
                    else None
                )
                code = read.main(
                    ["request", "gas", "--project", self.project.name, "--id", BOUND, "--result-format=json"]
                )
                result = json.loads(output.getvalue())
                self.assertEqual(
                    (code, result["status"], result["effect"], result.get("stage"), result.get("reason")),
                    (1, "rejected", "none", stage, reason),
                )
                store = self.history()
                self.assertIsNone(store.publication_receipt(store.find_attempt(result["request_ref"])[0]))
        self.assertFalse(list((self.project / "sources").rglob("manifest.json")))

    def test_publication_error_after_rename_preserves_unresolved_intent(self):
        folder = gas.ensure_folder(self.project, BOUND)
        self.place(folder, {"Code.gs": CODE})
        rename = Path.rename

        def fail_after_rename(source, target):
            rename(source, target)
            raise OSError(SLACK)

        with patch.object(Path, "rename", fail_after_rename), redirect_stdout(io.StringIO()) as output:
            code, store = self.request("--id", BOUND, "--result-format=json", review=self.confirm())
        result = json.loads(output.getvalue())
        self.assertEqual(
            (code, result["status"], result["effect"], result["safe_next"]),
            (3, "publication_unknown", "possibly_visible", "ask_human_reconcile"),
        )
        self.assertNotIn("public_artifact_ref", result)
        attempt = store.find_attempt(result["request_ref"])
        self.assertEqual(attempt[6], "VISIBLE_UNCONFIRMED")
        receipt = store.publication_receipt(attempt[0])
        self.assertEqual(receipt[-1], "PENDING")
        self.assertTrue((self.project / receipt[2] / "Code.gs").is_file())
        self.assertNotIn(SLACK, output.getvalue() + self.err.getvalue() + (self.home / "errors.log").read_text())
        with self.assertRaises(ValueError):
            gas.verify(self.project, BOUND, cell_exports.project_pseudonyms(self.project))

    def test_manifest_lists_digests_and_a_failed_replace_keeps_the_previous_copy(self):
        import hashlib

        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"Code.gs": CODE, "lib/Util.gs": "function util() {}"})
        self.assertEqual(self.request("--id", BOUND, review=self.confirm())[0], 0)
        pseudonyms = cell_exports.project_pseudonyms(self.project)
        shared = gas.verify(self.project, BOUND, pseudonyms)
        manifest = json.loads((shared / "manifest.json").read_text(encoding="utf-8"))
        for entry in manifest["files"]:
            self.assertEqual(hashlib.sha256((shared / entry["name"]).read_bytes()).hexdigest(), entry["sha256"])
        before = {p: p.read_bytes() for p in shared.rglob("*") if p.is_file()}
        self.place(folder, {"Code.gs": "function changed() {}"})
        # Fault the actual disclosure fence, not a test-only publication bypass.
        with patch.object(execution.Publication, "__call__", side_effect=RuntimeError("synthetic gate failure")):
            self.assertEqual(self.request("--id", BOUND, review=self.confirm())[0], 1)
        self.assertEqual(list(shared.parent.iterdir()), [shared])
        self.assertEqual({p: p.read_bytes() for p in shared.rglob("*") if p.is_file()}, before)
        self.assertEqual(gas.verify(self.project, BOUND, pseudonyms), shared)

        real_release = gas_records.gas_release

        def fail_active(project, label, release_id, path, digest, state, **kwargs):
            if state == "PUBLISHED":
                raise OSError("synthetic journal failure")
            return real_release(project, label, release_id, path, digest, state, **kwargs)

        with patch.object(gas_records, "gas_release", side_effect=fail_active):
            code, store = self.request("--id", BOUND, review=self.confirm())
        self.assertEqual(code, 3)
        self.assertEqual(
            store.db.execute("SELECT count(*) FROM publication_intents WHERE state='PENDING'").fetchone(), (1,)
        )
        self.assertEqual(gas.verify(self.project, BOUND, pseudonyms), shared)

    def test_a_reference_changed_during_review_stops_detailed_sharing(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"Code.gs": CODE})
        store = self.history()

        def selecting(project, sid, pseudonyms, full_books=None, **_):
            full_books.books.add(MASTER)  # the person checked this reference for this share
            bundle = gas.prepare(project, sid, "full", pseudonyms, full_books)
            self.assertIn(MASTER, bundle.disclosed_books())
            # Any policy change to the selected book during confirmation stops the share.
            store.update(MASTER, {}, auto_disclosure="full")
            store.update(MASTER, {}, auto_disclosure="limited")
            return bundle

        self.assertEqual(self.request("--id", BOUND, review=selecting)[0], 1)
        self.assertFalse(list((self.project / "sources").rglob("manifest.json")))
        self.assertEqual(self.request("--id", BOUND, review=self.confirm("full"))[0], 0)
        body = (gas.verify(self.project, BOUND, cell_exports.project_pseudonyms(self.project)) / "Code.gs").read_text(
            encoding="utf-8"
        )
        self.assertIn("売上明細", body)  # the bound book, chosen in full for this share
        self.assertNotIn(MASTER, body)  # an unselected reference stays a pseudonym
        self.assertNotIn("顧客台帳", body)

    def test_a_reference_revealed_in_a_later_included_file_still_stops_the_share_on_change(self):
        # Code.gs (processed first) and Report.gs both show MASTER in detail, but the
        # person excludes Code.gs from this share. The book is still disclosed by the
        # included Report.gs, so a setting change during confirmation stops the share.
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        code = "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n" % MASTER
        self.place(folder, {"Code.gs": code, "Report.gs": code})
        store = self.history()
        disclosed = []

        def selecting(project, sid, pseudonyms, full_books=None, **_):
            full_books.books.add(MASTER)  # the person checked this reference for this share
            bundle = gas.prepare(project, sid, "full", pseudonyms, full_books)
            bundle.results = [r for r in bundle.results if r.name == "Report.gs"]
            disclosed.append(bundle.disclosed_books())
            store.update(MASTER, {}, auto_disclosure="full")
            store.update(MASTER, {}, auto_disclosure="limited")
            return bundle

        self.assertEqual(self.request("--id", BOUND, review=selecting)[0], 1)
        self.assertEqual(disclosed, [frozenset({BOUND, MASTER})])
        self.assertFalse(list((self.project / "sources").rglob("manifest.json")))

    def test_declining_or_prohibiting_shares_nothing(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"Code.gs": CODE})
        code, store = self.request("--id", BOUND, review=lambda *a, **k: None)
        self.assertEqual(code, 1)
        self.assertFalse((self.project / "sources").exists())
        self.assertEqual(store.history()[0][1:3], (BOUND, "見送り"))
        store.update(BOUND, {"gas": ("禁止", 0)})
        code, _ = self.request("--id", BOUND, review=AssertionError)
        self.assertEqual(code, 1)
        self.assertFalse((self.project / "sources").exists())
        with self.assertRaises(ValueError):
            store.update(BOUND, {"gas": ("許可", 0)})

    def test_rejected_gas_share_blocks_the_ai_until_released(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"Code.gs": CODE})
        self.assertEqual(self.request("--id", BOUND, review=lambda *a, **k: gas.REJECTED)[0], 1)
        with patch.object(gas, "review") as screen:
            self.assertEqual(read.main(["request", "gas", "--project", self.project.name, "--id", BOUND]), 1)
        screen.assert_not_called()  # Stopped at admission: the person is not asked again.
        store = self.history()
        self.assertTrue(store.read_vetoed(BOUND, "gas"))
        self.assertFalse((self.project / "sources").exists())

    def test_full_disclosure_is_one_time_and_stores_nothing(self):
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"Code.gs": CODE})

        def full(project, sid, pseudonyms, full_books=None, **_):
            return gas.prepare(project, sid, "full", pseudonyms, {sid})

        self.assertEqual(self.request("--id", BOUND, review=full)[0], 0)
        # Chosen for this share only: nothing stored changes, and the share-time
        # revealed set is recorded only in the private record. The public manifest carries
        # a non-secret format identifier and no raw book list.
        self.assertEqual(self.history().auto_disclosure(BOUND), "limited")
        names = cell_exports.project_pseudonyms(self.project)
        shared = gas.verify(self.project, BOUND, names)
        manifest = json.loads((shared / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["disclosure"], "full")
        self.assertNotIn("revealed_books", manifest)
        self.assertEqual(manifest["revealed_books_format"], gas.REVEALED_BOOKS_FORMAT)
        self.assertEqual(gas_records.gas_disclosed_books(shared), [BOUND])
        self.assertIn("売上明細", (shared / "Code.gs").read_text(encoding="utf-8"))

    def test_gas_target_must_be_unambiguous_before_share_or_verify(self):
        base = ["--project", self.project.name]
        for target in (
            ["--standalone", ""],
            ["--standalone="],
            ["--standalone", "集計①"],
            ["--standalone", "申込", "--standalone=集計"],
            ["--standalone", "申込", "--standalone"],
            ["--standalone", "--standalone"],
            ["--id", BOUND, "--id=" + MASTER],
            ["--id", BOUND, "--id", BOUND],
        ):
            for mode in ([], ["--verify"]):
                with self.subTest(target=target, mode=mode), self.assertRaises(execution.Rejected):
                    execution.read_request("gas", base + target + mode)

    def test_standalone_labels_allow_width_and_case_but_not_compatibility_aliases(self):
        self.assertEqual(gas.standalone_label("ｶﾞｽＡ１"), gas.standalone_label("ガスa1"))
        for alias, existing in (
            ("集計①", "集計1"),
            ("第Ⅳ期", "第iv期"),
            ("㍿管理", "株式会社管理"),
            ("Straße", "strasse"),
        ):
            with self.subTest(alias=alias):
                with self.assertRaises(ValueError):
                    gas.standalone_label(alias)
                self.assertFalse(gas.is_standalone(f"{gas.STANDALONE}-{alias}"))
                self.assertTrue(gas.is_standalone(f"{gas.STANDALONE}-{existing}"))

    def test_standalone_detail_is_per_review_and_selects_its_references(self):
        names = cell_exports.project_pseudonyms(self.project)
        store = self.history()
        code = (
            f"// 合成コメント\nconst SLACK_TOKEN = '{SLACK}';\n"
            f"SpreadsheetApp.openById('{MASTER}').getSheetByName('顧客台帳');"
        )

        def detail(project, sid, pseudonyms, full_books, *, standalone, **_):
            self.assertIsNone(sid)
            return gas.prepare(project, sid, "full", pseudonyms, full_books, standalone=standalone)

        def selecting(project, sid, pseudonyms, full_books, *, standalone, **_):
            full_books.books.add(MASTER)
            return detail(project, sid, pseudonyms, full_books, standalone=standalone)

        for target in (["--standalone"], ["--standalone", "申込"]):
            label = gas.standalone_label(*target[1:])
            self.place(gas.ensure_folder(self.project, standalone=label), {"Main.gs": code})
            # Unselected, the referenced book stays a pseudonym even in full.
            self.assertEqual(self.request(*target, review=detail)[0], 0, self.err.getvalue())
            folder, raw, files = gas.verified_contents(self.project, None, names, standalone=label)
            self.assertEqual(json.loads(raw)["disclosure"], "full")
            self.assertNotIn("revealed_books", json.loads(raw))
            self.assertEqual(json.loads(raw)["revealed_books_format"], gas.REVEALED_BOOKS_FORMAT)
            self.assertEqual(gas_records.gas_disclosed_books(folder), [])
            body = files["Main.gs"].decode()
            self.assertIn("合成コメント", body)
            self.assertIn(names.sheet(MASTER, "顧客台帳"), body)
            for private in (MASTER, "顧客台帳", SLACK):
                self.assertNotIn(private, body)

            # Explicitly selected for this share, its detail is shown and recorded.
            self.assertEqual(self.request(*target, review=selecting)[0], 0, self.err.getvalue())
            folder, raw, files = gas.verified_contents(self.project, None, names, standalone=label)
            self.assertNotIn("revealed_books", json.loads(raw))
            self.assertEqual(json.loads(raw)["revealed_books_format"], gas.REVEALED_BOOKS_FORMAT)
            self.assertEqual(gas_records.gas_disclosed_books(folder), [MASTER])
            body = files["Main.gs"].decode()
            self.assertIn(MASTER, body)
            self.assertIn("顧客台帳", body)
            self.assertNotIn(SLACK, body)

            def changed(*args, **kwargs):
                bundle = selecting(*args, **kwargs)
                self.assertIn(MASTER, bundle.disclosed_books())
                store.update(MASTER, {}, auto_disclosure="full")
                store.update(MASTER, {}, auto_disclosure="limited")
                return bundle

            self.assertEqual(self.request(*target, review=changed)[0], 1)
            self.assertEqual(gas.verified_contents(self.project, None, names, standalone=label)[0], folder)

    def test_standalone_scripts_have_their_own_folder(self):
        folder = gas.ensure_folder(self.project)
        self.place(
            folder,
            {
                "Main.gs": "function run() { SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); "
                "SpreadsheetApp.getActiveSpreadsheet(); }" % MASTER
            },
        )
        code, store = self.request("--standalone", review=self.confirm())
        self.assertEqual(code, 0, self.err.getvalue())
        names = cell_exports.project_pseudonyms(self.project)
        shared = gas.verify(self.project, None, names)
        body = (shared / "Main.gs").read_text(encoding="utf-8")
        self.assertIn(names.sheet(MASTER, "顧客台帳"), body)
        manifest = json.loads((shared / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["binding"], "standalone")
        active = [r for r in manifest["references"] if r["api"] == "getActiveSpreadsheet"]
        self.assertEqual(active[0]["resolved"], False)
        self.assertEqual(store.history()[0][1], gas.STANDALONE)

    def test_receiver_runs_the_same_request(self):
        from spsheet_auto import server

        folder = gas.ensure_folder(self.project, BOUND, "売上")
        self.place(folder, {"Code.gs": CODE})
        with patch.object(gas, "review", side_effect=self.confirm()):
            code, message = server.dispatch(
                text_request({"read": "gas", "args": ["--project", self.project.name, "--id", BOUND]})
            )
        self.assertEqual(code, 0, message)
        self.assertIn("sources/spreadsheet-", message)
        for value in CANARIES + TEXT:
            self.assertNotIn(value, message)
        self.assertEqual(server.dispatch(text_request({"read": "gas", "args": ["--project", self.project.name]}))[0], 2)

    def test_window_shares_only_after_confirmation(self):
        import tkinter as tk

        root = tk_root()

        def close():
            try:
                root.destroy()
            except tk.TclError:
                pass

        self.addCleanup(close)
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        names = cell_exports.project_pseudonyms(self.project)
        app = gas.GasReview(root, self.project, BOUND, names)
        self.assertEqual(str(app.share_button.cget("state")), "disabled")
        self.place(folder, {"Code.gs": CODE, "Unreadable.gs": "function ("})
        app.reload()
        self.assertNotIn(SLACK, app.preview.get("1.0", "end"))
        with patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
            app.share()
        self.assertEqual([call.kwargs["default"] for call in confirm.call_args_list], ["no"])
        # With selection changed, decline confirms once (default Cancel) and keeps the choice.
        app.choice.set("full")
        with patch("tkinter.messagebox.askokcancel", return_value=False) as discard_confirm:
            app.cancel()
        self.assertEqual(discard_confirm.call_count, 1)
        self.assertEqual(discard_confirm.call_args.kwargs["default"], "cancel")
        self.assertEqual(app.choice.get(), "full")
        app.choice.set("limited")
        self.assertTrue(root.winfo_exists())
        self.assertIsNone(app.result)
        # A failure inside the window is logged by type only and disables sharing.
        with (
            patch.object(gas, "prepare", side_effect=UnicodeDecodeError("utf-8", SLACK.encode(), 0, 1, "canary")),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            root.after(0, app.reload)  # Tk routes the exception to report_callback_exception
            pump(root)
        self.assertEqual(str(app.share_button.cget("state")), "disabled")
        self.assertNotIn(SLACK, stderr.getvalue() + (self.home / "errors.log").read_text(encoding="utf-8"))
        app.reload()
        if os.environ.get("SPSHEET_CAPTURE_TK") == "1" and os.name == "nt":
            from tk_screenshot import capture_tk_window

            root.deiconify()
            root.title("spsheet-test-gas-share-review")
            capture_tk_window(root, "gas-share-review.png")
        # Highlight tags mark redacted secrets and business text.
        self.assertTrue(app.preview.tag_ranges("secret"))
        self.assertTrue(app.preview.tag_ranges("redacted"))
        self.assertTrue(app.preview.tag_ranges("syn_keyword"))
        # A redacted marker inside a coloured string keeps the marker's colours.
        self.assertEqual(app.preview.tag_names(app.preview.tag_ranges("redacted")[0])[-1], "redacted")
        # Find searches only the disclosed body; an excluded file shows its state, not its body.
        app.find_text.set("SLACK_TOKEN")
        self.assertTrue(app.preview.tag_ranges("found"))
        app.toggle_included()
        self.assertNotIn("SLACK_TOKEN", app.preview.get("1.0", "end"))
        self.assertIn("除外", app.preview.get("1.0", "end"))
        self.assertFalse(app.preview.tag_ranges("found"))
        self.assertFalse(any(app.preview.tag_ranges(tag) for tag in gas.SYNTAX_TAGS))
        app.toggle_included()
        app.find_text.set("")
        # Full disclosure is a one-time preview choice: it starts masked and
        # switching back stores nothing. A detected reference to another book
        # starts unchecked (pseudonym) and is shown in detail only when checked.
        self.assertEqual(app.choice.get(), "limited")
        self.assertIn(MASTER, app.reference_vars)
        self.assertFalse(app.reference_vars[MASTER].get())
        self.assertNotIn(MASTER, app.books.books)
        app.choice.set("full")
        app._on_level_change()
        self.assertEqual(app.bundle.disclosure, "full")
        self.assertIn(MASTER, app.bundle.referenced)
        self.assertNotIn(MASTER, app.bundle.disclosed_books())
        self.assertNotIn("顧客台帳", app.preview.get("1.0", "end"))
        app.reference_vars[MASTER].set(True)
        app._toggle_reference(MASTER)
        self.assertIn(MASTER, app.books.books)
        self.assertIn(MASTER, app.bundle.disclosed_books())
        self.assertIn("顧客台帳", app.preview.get("1.0", "end"))
        self.assertIn(MASTER, app.preview.get("1.0", "end"))
        app.reference_vars[MASTER].set(False)
        app._toggle_reference(MASTER)
        self.assertNotIn(MASTER, app.bundle.disclosed_books())
        app.choice.set("limited")
        app._on_level_change()
        self.assertEqual(app.bundle.disclosure, "limited")
        with patch("tkinter.messagebox.askyesno", return_value=True):
            app.share()
        self.assertEqual([r.name for r in app.result.shared], ["Code.gs"])
        # The person confirmed "1 file is not shared": the result must keep saying so.
        self.assertEqual([r.name for r in app.result.results if r.text is None], ["Unreadable.gs"])

    def test_preview_discloses_only_shared_bodies(self):
        shared, unparsed = (
            gas_redact.Result("Code.gs", "body"),
            gas_redact.Result("Bad.gs", None, "構文を解析できません"),
        )
        self.assertEqual(gas.preview_body(shared, {"Code.gs"}), ("body", True))
        for result, included in ((shared, set()), (unparsed, {"Bad.gs"})):
            text, disclosed = gas.preview_body(result, included)
            self.assertFalse(disclosed)
            self.assertNotIn("body", text)

    def test_syntax_spans_by_file_type(self):
        def spans(name, text):
            return {(tag, text[start:end]) for tag, start, end in gas.syntax_spans(name, text)}

        # Offsets index the original text, CRLF and non-ASCII included.
        js = spans("Code.GS", '// メモ\r\nconst ifx = "a // b"; return 0x1F;')
        self.assertLessEqual(
            {("syn_keyword", "const"), ("syn_keyword", "return"), ("syn_string", '"a // b"'), ("syn_number", "0x1F")},
            js,
        )
        self.assertTrue(any(tag == "syn_comment" and value.startswith("// メモ") for tag, value in js))
        self.assertNotIn(("syn_keyword", "if"), js)  # keywords inside names stay plain
        page = spans("Page.htm", "<!-- c --><div class=\"x\"><?= f(1) ?><script>var a = 'b';</script><p>if return</p>")
        self.assertLessEqual(
            {
                ("syn_comment", "<!-- c -->"),
                ("syn_tag", "div"),
                ("syn_name", "class"),
                ("syn_string", '"x"'),
                ("syn_tag", "<?= f(1) ?>"),
                ("syn_keyword", "var"),
                ("syn_string", "'b'"),
            },
            page,
        )
        self.assertNotIn(("syn_keyword", "return"), page)  # page text is not script
        manifest = spans("appsscript.json", '{"timeZone": "Asia/Tokyo", "x": [1, true]}')
        self.assertLessEqual({("syn_string", '"Asia/Tokyo"'), ("syn_number", "1"), ("syn_keyword", "true")}, manifest)
        self.assertEqual(gas.syntax_spans("notes.txt", "if"), [])
        # Unterminated constructs stay within the text instead of failing.
        for name in ("a.gs", "a.html", "a.json"):
            for text in ("/* open", '"open', "<!-- open", "<? open", "<script>var", '{"a": '):
                spans_ = gas.syntax_spans(name, text)
                self.assertTrue(all(0 <= s < e <= len(text) and tag in gas.SYNTAX_TAGS for tag, s, e in spans_))

    def test_full_disclosure_block_comment_preserves_delimiters_and_uppercase_ext(self):
        names = Pseudonyms(b"k" * 32)
        src = "/*password=secret12345*/\n/*https://example.com/hook?token=mysecret*/\nfunction f() { return 1; }\n"
        results = gas_redact.process(
            {"Code.GS": src, "Page.HTML": "<div>ok</div>"}, gas_redact.Context(names, "full", BOUND)
        )
        self.assertEqual([r.name for r in results], ["Code.GS", "Page.HTML"])
        self.assertIsNotNone(results[0].text)
        self.assertIsNotNone(results[1].text)
        self.assertIn("/*〈秘密〉*/", results[0].text)
        lines = results[0].text.splitlines()
        self.assertTrue(lines[1].startswith("/*https://example.com/hook?") and lines[1].endswith("*/"), lines[1])
        self.assertIn("〈秘密〉", lines[1])
        self.assertNotIn("secret12345", results[0].text)
        self.assertNotIn("mysecret", results[0].text)

    def test_audit_hardening_urls_templates_and_multi_role_references(self):
        names = Pseudonyms(b"k" * 32)
        src = (
            f'const u = "https://docs.google.com/spreadsheets/d/{BOUND}/edit#password=SuperSecret123";\n'
            f'const u2 = "https://docs.google.com/spreadsheets/d/{BOUND}/edit?note={SLACK}";\n'
            'const w = "https://hooks.slack.com./services/T0SYNTH/B0SYNTH/abc123";\n'
            f'const other = SpreadsheetApp.openById("{MASTER}");\n'
            'const sharedName = "秘密タブ名";\n'
            "other.getSheetByName(sharedName);\n"
            "other.getRangeByName(sharedName);\n"
            "const selfBook = SpreadsheetApp.getActiveSpreadsheet();\n"
            'const selfName = "自ブックタブ";\n'
            "selfBook.getSheetByName(selfName);\n"
            "selfBook.getRangeByName(selfName);\n"
        )
        full = gas_redact.process({"Code.gs": src}, gas_redact.Context(names, "full", BOUND))[0]
        self.assertIsNotNone(full.text)
        for leaked in ("SuperSecret123", SLACK, "T0SYNTH", "秘密タブ名"):
            self.assertNotIn(leaked, full.text)
        self.assertIn("https://hooks.slack.com./〈秘密〉", full.text)
        self.assertIn("自ブックタブ", full.text)

        tmpl = (
            "const a = `${p}SECRET123`;\n"
            "const b = `${p}APIKEY${q}`;\n"
            "const c = `${p}!SECRET123`;\n"
            "const r1 = `${sheet}!A1:B2`;\n"
            "const r2 = `A1:${row}`;\n"
            "const r3 = `${sheet}!A${row}:C${last}`;\n"
            "const r4 = `$A$1:${col}$10`;\n"
            "const r5 = `${sheet}!A2:F`;\n"
        )
        lim = gas_redact.process({"Code.gs": tmpl}, gas_redact.Context(names, "limited", BOUND))[0]
        self.assertIsNotNone(lim.text)
        for leaked in ("SECRET123", "APIKEY"):
            self.assertNotIn(leaked, lim.text)
        for kept in ("!A1:B2", "A1:", "!A", ":C", "$A$1:", "$10", "!A2:F"):
            self.assertIn(kept, lim.text)

    def test_static_templates_follow_the_same_disclosure_rules_as_strings(self):
        names = Pseudonyms(b"k" * 32)
        source = (
            "function read() {\n"
            f"  const other = SpreadsheetApp.openById(`{MASTER}`);\n"
            "  other.getSheetByName(`顧客台帳`);\n"
            "  other.getRangeByName(`消費税率`);\n"
            "  other.getRange('B2').setFormula(`=SUM('顧客台帳'!A1)`);\n"
            "}\n"
        )
        full = gas_redact.process({"Code.gs": source}, gas_redact.Context(names, "full", BOUND, {BOUND}))[0]
        self.assertIsNotNone(full.text, full.reason)
        for leaked in (MASTER, "顧客台帳", "消費税率"):
            self.assertNotIn(leaked, full.text)
        self.assertIn(names.spreadsheet(MASTER), full.text)
        self.assertIn(names.sheet(MASTER, "顧客台帳"), full.text)
        self.assertIn(names.named_range(MASTER, "消費税率"), full.text)
        refs = {(r["api"], r["target"]) for r in full.references}
        self.assertIn(("getSheetByName", names.sheet(MASTER, "顧客台帳")), refs)
        limited = gas_redact.process({"Code.gs": source}, gas_redact.Context(names, "limited", BOUND))[0]
        self.assertIsNotNone(limited.text, limited.reason)
        for leaked in (MASTER, "顧客台帳", "消費税率"):
            self.assertNotIn(leaked, limited.text)
        self.assertIn(names.spreadsheet(MASTER), limited.text)

    def test_full_hides_computed_names_and_file_ids_of_books_not_selected(self):
        source = (
            "function read(n) {\n"
            f'  const other = SpreadsheetApp.openById("{MASTER}");\n'
            "  other.getRange(`顧客台帳!A1:${n}`);\n"
            '  other.getRange("顧客台帳!B" + n);\n'
            "  other.getSheetByName(n ? '顧客台帳' : `顧客台帳${n}`);\n"
            "  other.getRange('A1').setFormula(`=SUM('顧客台帳'!A${n})`);\n"
            "  const area = `顧客台帳!C${n}`;\n"
            "  other.getRange(area);\n"
            "  other.getRange('D' + n);\n"
            f'  DriveApp.getFileById("{MASTER}");\n'
            "  let tab = other.getActiveSheet();\n"
            "  if (tab.getName() === '顧客台帳') tab = other.getSheets()[0];\n"
            "  console.log(`合計 ${n}`);\n"
            "}\n"
            "function again() { const tab = SpreadsheetApp.getActiveSheet(); }\n"
        )
        names = Pseudonyms(b"k" * 32)
        for allowed in ({BOUND}, {BOUND, MASTER}):
            with self.subTest(allowed=len(allowed)):
                context = gas_redact.Context(names, "full", BOUND, allowed)
                result = gas_redact.process({"Code.gs": source}, context)[0]
                self.assertIsNotNone(result.text, result.reason)
                self.assertIn("合計 ", result.text)
                self.assertIn('getRange("D"' if '"D"' in result.text else "getRange('D'", result.text)
                if MASTER in allowed:
                    self.assertIn("`顧客台帳!A1:${n}`", result.text)
                    self.assertIn(f'getFileById("{MASTER}")', result.text)
                else:
                    self.assertNotIn("顧客台帳", result.text)
                    self.assertNotIn(MASTER, result.text)

    def test_full_hides_names_compared_with_each_sheet_of_a_book_not_selected(self):
        loops = {
            "for-of": "for (const s of o.getSheets()) { if (s.getName() === '顧客台帳') s.hideSheet(); }",
            "forEach": "o.getSheets().forEach(s => { if (s.getName() === '顧客台帳') s.hideSheet(); });",
            "find": "const t = o.getSheets().find((s) => s.getName() === '顧客台帳');",
            "chain": "o.getSheets().filter(function (s, i) { return s.getName() != '顧客台帳'; }).forEach(s => {});",
            "filtered": "o.getSheets().slice(1).forEach(s => { switch (s.getName()) { case '顧客台帳': break; } });",
            "index": "var a = o.getSheets(); for (var i = 0; i < a.length; i++) if (a[i].getName() == '顧客台帳') a[i].hideSheet();",
            "list": "o.getSheets().forEach(s => { if (['顧客台帳'].includes(s.getName())) s.hideSheet(); });",
            "named list": "const skip = ['顧客台帳']; for (const s of o.getSheets()) if (skip.indexOf(s.getName()) < 0) s.hideSheet();",
        }
        loops |= {
            "parentheses": "o.getSheets().forEach(s => { if ((s.getName()) === ('顧客台帳')) s.hideSheet(); });",
            "reversed": "o.getSheets().forEach(s => { if ('顧客台帳' !== ((s).getName())) s.hideSheet(); });",
            "list parentheses": "o.getSheets().forEach(s => (['顧客台帳']).includes((s.getName())));",
            "found": "const t = o.getSheets().find(s => s.isSheetHidden()); if (t.getName() === '顧客台帳') t.showSheet();",
            "later": "let t = null; t = o.getSheets()[0]; if (t.getName() === '顧客台帳') t.hideSheet();",
            "outer loop variable": "let t; for (t of o.getSheets()) if (t.getName() === '顧客台帳') t.hideSheet();",
            "parenthesized callback": "o.getSheets().forEach((s => s.getName() === '顧客台帳'));",
            "constant argument": "const tab = '顧客台帳'; o.getSheetByName(/* tab */ (tab));",
            "callback comments": "o.getSheets().forEach(/* item */ s => s.getName(/* no args */) === '顧客台帳');",
            "destructuring assignment": "let t; [t] = o.getSheets(); if (t.getName() === '顧客台帳') t.hideSheet();",
            "assignment after loop": "let t; for (t of o.getSheets()) {} if (t && t.getName() === '顧客台帳') t.hideSheet();",
            "callback parameter comment": "o.getSheets().forEach((/* item */ s) => s.getName() === '顧客台帳');",
            "second sort parameter": "o.getSheets().sort((a, b) => b.getName() === '顧客台帳' ? 1 : 0);",
            "reduce element": "o.getSheets().reduce((n, s) => n + (s.getName() === '顧客台帳'), 0);",
            "findLast callback": "o.getSheets().findLast((s) => s.getName() === '顧客台帳');",
            "var loop binding escapes loop": "for (var t of o.getSheets()) {} if (t && t.getName() === '顧客台帳') t.hideSheet();",
            "array destructuring": "const [t] = o.getSheets(); if (t.getName() === '顧客台帳') t.hideSheet();",
            "conditional binding": "const t = true ? o.getSheets()[0] : null; if (t && t.getName() === '顧客台帳') t.hideSheet();",
            "existing or new": "const t = o.getSheetByName('q') || o.insertSheet('q'); if (t.getName() === '顧客台帳') t.hideSheet();",
            "assigned in place": "let t; if ((t = o && o.getActiveSheet()).getName() === '顧客台帳') t.hideSheet();",
            "renamed": "o.insertSheet().setName('顧客台帳');",
            "renamed variable": "const t = o.getSheets()[0].activate(); t.setName('顧客台帳');",
            "copied to another book": "SpreadsheetApp.getActiveSheet().copyTo(o).setName('顧客台帳');",
            "activated": "o.setActiveSheet(o.getSheetByName('q')).setName('顧客台帳');",
            "activated by the app": "if (SpreadsheetApp.setActiveSheet(o.getSheets()[0]).getName() === '顧客台帳') f();",
            "default element": "const [s=null]=o.getSheets(); if(s && s.getName()==='顧客台帳') s.hideSheet();",
            "default parameter": "o.getSheets().forEach((s=null)=>s.getName()==='顧客台帳');",
            "added": "o.insertSheet('顧客台帳');",
            "clear and rename": "o.insertSheet().clear().setName('顧客台帳');",
            "hide and rename": "o.getSheets()[0].hideSheet().setName('顧客台帳');",
            "last index": "o.getSheets().forEach(t=>['顧客台帳'].lastIndexOf(t.getName()));",
            "set membership": "o.getSheets().forEach(t=>new Set(['顧客台帳']).has(t.getName()));",
            "comments are not arguments": "o.getSheetByName(/* tab */ '顧客台帳').getName();",
        }
        # The other function gives the same names to the bound spreadsheet, and to things that are not sheets.
        own = (
            "function own() { const o = SpreadsheetApp.getActive(); const a = o.getSheets();"
            " for (const s of a) if (s.getName() === '自分の表') s.hideSheet();"
            " DriveApp.getFiles().forEach(s => { if (s.getName() === '普通のファイル') s.setTrashed(true); });"
            " SpreadsheetApp.getActive().insertSheet().setName('自分の新しい表');"
            " DriveApp.getFileById(id).setName('ファイルの新しい名前'); }\n"
            "function unrelated() { let s, t, a; s = 1; t = 42; a = []; }\n"
        )
        for name, body in loops.items():
            source = f'function f() {{ const o = SpreadsheetApp.openById("{MASTER}"); {body} }}\n{own}'
            for allowed in ({BOUND}, {BOUND, MASTER}):
                with self.subTest(name, allowed=len(allowed)):
                    context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, allowed)
                    result = gas_redact.process({"Code.gs": source}, context)[0]
                    self.assertIsNotNone(result.text, result.reason)
                    self.assertEqual("顧客台帳" in result.text, MASTER in allowed)
                    self.assertIn("自分の表", result.text)
                    self.assertIn("普通のファイル", result.text)
                    self.assertIn("自分の新しい表", result.text)
                    self.assertIn("ファイルの新しい名前", result.text)

    def test_template_reference_selects_only_the_exact_book(self):
        source = (
            f"SpreadsheetApp.openById(`{MASTER}\\x41`).getSheetByName('末尾あり');"
            f"SpreadsheetApp.openById(`${{/* id */ '{MASTER}'}}`).getSheetByName('末尾なし');"
        )
        for book in (MASTER, MASTER + "A"):
            context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, {BOUND, book})
            result = gas_redact.process({"Code.gs": source}, context)[0]
            self.assertIsNotNone(result.text, result.reason)
            self.assertEqual("末尾あり" in result.text, book != MASTER)
            self.assertEqual("末尾なし" in result.text, book == MASTER)

    def test_sheet_bindings_cross_files_but_local_names_take_precedence(self):
        files = {
            "Use.gs": """
                function use() { if (tab.getName() === "別の表") tab.hideSheet(); }
                function local() { const tab = SpreadsheetApp.getActiveSheet(); tab.setName("自分の表"); }
                function other() { const tab = DriveApp.getFileById(id); tab.setName("ファイル"); }
                function mixed() {
                    const [s=tab] = SpreadsheetApp.getActive().getSheets();
                    if (s.getName() === "未確定") s.hideSheet();
                }
            """,
            "Global.gs": f'const tab = SpreadsheetApp.openById("{MASTER}").getSheets()[0];',
        }
        for allowed in ({BOUND}, {BOUND, MASTER}):
            context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, allowed)
            result = gas_redact.process(files, context)[0]
            self.assertIsNotNone(result.text, result.reason)
            self.assertEqual("別の表" in result.text, MASTER in allowed)
            self.assertIn("自分の表", result.text)
            self.assertIn("ファイル", result.text)
            self.assertNotIn("未確定", result.text)

    def test_a_variable_updated_from_itself_many_times_is_processed_quickly(self):
        # Following every definition of r at every step grew exponentially: 40 steps would never finish.
        step = "r = r.offset(1, 0); r.setValue('=顧客台帳!A1');"
        source = f'function f() {{ let r = SpreadsheetApp.openById("{MASTER}").getRange("A1"); {step * 40} }}'
        context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, {BOUND})
        self.assertNotIn("顧客台帳", gas_redact.process({"Code.gs": source}, context)[0].text)

    def test_a_variable_updated_from_itself_stays_in_its_book_unless_another_book_is_assigned(self):
        start = "let r = SpreadsheetApp.getActiveSheet().getRange('A1'); r = r.offset(1, 0);"
        other = f"SpreadsheetApp.openById('{MASTER}').getRange('A1')"
        write = "r.setValue('=顧客台帳!A1');"
        for body, shown in (
            (f"{start} {write}", True),
            (f"{start} r = {other}; {write}", False),
            (f"{start} let q = r; q = {other}; r = q.offset(1, 0); {write}", False),
            (f"function g(r) {{ r = r.offset(1, 0); {write} }} {start}", False),
            (f"{start} [{other}].forEach(r => {{ {write} }});", False),
            ("let r; r = r.offset(1, 0); " + write, False),
        ):
            with self.subTest(body):
                context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, {BOUND})
                result = gas_redact.process({"Code.gs": f"function f() {{ {body} }}"}, context)[0]
                self.assertEqual("顧客台帳" in result.text, shown)

    def test_a_sheet_variable_that_cannot_be_followed_is_not_shown_as_the_bound_book(self):
        sources = (
            "const o = SpreadsheetApp.getActive();\n"
            f'function f(x) {{ if (x) {{ var o = SpreadsheetApp.openById("{MASTER}"); }} BODY }}\n',
            f'function f() {{ let o = SpreadsheetApp.getActive(); o = SpreadsheetApp.openById("{MASTER}"); BODY }}\n',
            f'function f() {{ for (const o of [SpreadsheetApp.openById("{MASTER}")]) {{ BODY }} }}\n',
        )
        body = "for (const s of o.getSheets()) if (s.getName() === '顧客台帳') s.hideSheet();"
        for source in sources:
            with self.subTest(source):
                context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, {BOUND})
                result = gas_redact.process({"Code.gs": source.replace("BODY", body)}, context)[0]
                self.assertIsNotNone(result.text, result.reason)
                self.assertNotIn("顧客台帳", result.text)

    def full(self, source, name="Code.gs", allowed=(BOUND,)):
        context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, set(allowed))
        files = source if isinstance(source, dict) else {name: source}
        return gas_redact.process(files, context)

    def test_tab_names_of_a_book_not_selected_are_hidden_however_the_code_reaches_them(self):
        other = f"const o = SpreadsheetApp.openById('{MASTER}');"
        cases = {
            "getSheetName": "if (o.getSheets()[0].getSheetName() === '顧客台帳') f();",
            "active sheet of a book": "if (o.getSheetName() === '顧客台帳') f();",
            "whole array": "o.getSheets().forEach((s, i, all) => all[0].getName() === '顧客台帳');",
            "whole array in reduce": "o.getSheets().reduce((n, s, i, all) => all[i].getName() === '顧客台帳', 0);",
            "accumulator": "o.getSheets().reduce((a, b) => a.getName() === '顧客台帳' ? a : b);",
            "accumulator from the right": "o.getSheets().reduceRight((a, b) => a.getName() === '顧客台帳' ? a : b);",
            "initial accumulator": "[1].reduce((a, n) => a.getName() === '顧客台帳' ? a : a, o.getSheets()[0]);",
            "subscript call": "o['getSheetByName']('顧客台帳');",
            "subscript comparison": "if (o.getSheets()[0]['getName']() === '顧客台帳') f();",
            "name in a variable": "const n = o.getSheets()[0].getName(); if (n === '顧客台帳') f();",
            "names in a list": "o.getSheets().map(s => s.getName()).includes('顧客台帳');",
            "renamed constant": "const A = '顧客台帳'; const b = A; o.getSheetByName(b);",
            "nested constant": "const C = {tabs: {main: '顧客台帳'}}; o.getSheetByName(C.tabs.main);",
            "part of an object": "const C = {tabs: {main: '顧客台帳'}}; const t = C.tabs; o.getSheetByName(t['main']);",
            "destructured constant": "const {main: m} = {main: '顧客台帳'}; o.getSheetByName(m);",
            "list of names": "['顧客台帳', 'q'].forEach(n => o.getSheetByName(n));",
            "list filled later": "const L = []; L.push('顧客台帳'); L.forEach(n => o.getSheetByName(n));",
            "computed key": "const C = {main: '顧客台帳'}; o.getSheetByName(C[key]);",
            "constant in a range": "const A = '顧客台帳'; o.getRange(A + '!A1');",
            "constant in a template": "const A = '顧客台帳'; o.getRange(`${A}!A1:B${n}`);",
            "iterator": "for (const [i, s] of o.getSheets().entries()) if (s.getName() === '顧客台帳') f();",
            "values": "for (const s of o.getSheets().values()) if (s.getName() === '顧客台帳') f();",
            "joined lists": "[].concat(o.getSheets()).forEach(s => s.getName() === '顧客台帳');",
            "converted text": "const A = '顧客台帳'; o.getSheetByName(A.trim()); o.getSheetByName(String(A));",
            "values of an object": "const C = {a: '顧客台帳'}; Object.values(C).forEach(n => o.getSheetByName(n));",
            "entries of an object": "Object.entries({a: '顧客台帳'}).forEach(([k, n]) => o.getSheetByName(n));",
            "names of properties": "const C = {'顧客台帳': 1}; for (const n in C) o.getSheetByName(n);",
            "keys": "Object.keys({'顧客台帳': 1}).forEach(n => o.getSheetByName(n));",
            "spread argument": "const L = ['顧客台帳']; o.getSheetByName(...L);",
            "item of joined lists": "const L = ['q'].concat(['顧客台帳']); o.getSheetByName(L[1]);",
            "copied object": "const C = JSON.parse(JSON.stringify({a: '顧客台帳'})); o.getSheetByName(C.a);",
            "map": "const M = new Map([['a', '顧客台帳']]); o.getSheetByName(M.get('a'));",
            "added text": "let A = 'q'; A += '顧客台帳'; o.getSheetByName(A);",
            "own function": "const g = (b, n) => b.getSheetByName(n); g(o, '顧客台帳');",
            "own function by name": "function g(n) { o.getSheetByName(n); } ['顧客台帳'].forEach(g);",
            "result of a function": "const g = () => '顧客台帳'; o.getSheetByName(g());",
            "sheet given to a function": "const g = x => x.getName() === '顧客台帳'; o.getSheets().filter(g);",
            "converted name": "if (o.getSheets()[0].getName().trim() === '顧客台帳') f();",
            "start of a name": "if (o.getSheets()[0].getName().startsWith('顧客台帳')) f();",
            "pattern for a name": "if (/顧客台帳/.test(o.getSheets()[0].getName())) f();",
            "sheets by name": "const m = {}; o.getSheets().forEach(s => { m[s.getName()] = s; }); m['顧客台帳'].clear();",
            "table by name": "const m = {'顧客台帳': 1}; f(m[o.getSheets()[0].getName()]);",
        }
        for depth in (5, 6, 7, 12):
            nested = "{x: " * depth + "'顧客台帳'" + "}" * depth
            cases[f"{depth} levels"] = f"const c = {nested}; o.getSheetByName(c{'.x' * depth});"
        for name, body in cases.items():
            for allowed in ((BOUND,), (BOUND, MASTER)):
                with self.subTest(name, allowed=len(allowed)):
                    result = self.full(f"function f() {{ {other} {body} }}", allowed=allowed)[0]
                    self.assertIsNotNone(result.text, result.reason)
                    # Another caller could give a function a sheet of a book that is not selected.
                    passed = name in ("own function", "sheet given to a function")
                    self.assertEqual("顧客台帳" in result.text, MASTER in allowed and not passed)

    def test_names_that_are_not_tabs_of_a_hidden_book_stay_readable(self):
        o = f"const o = SpreadsheetApp.openById('{MASTER}'); const s = o.getSheets()[0]; const n = s.getName();"
        for name, body in {
            "file": "const g = DriveApp.getFilesByName(n).next(); if (g.getName() === '見積書') f();",
            "form item": "FormApp.getActiveForm().getItems().forEach(i => i.getTitle().trim() === '見積書');",
            "cell": "if (s.getRange('A1').getValue() === '見積書') f();",
            "cell of a sheet found by name": "if (o.getSheetByName(n).getRange('A1').getValue().trim() === '見積書') f();",
            "stored setting": "if (CacheService.getScriptCache().get(n) === '見積書') f();",
            "row found by name": "if (s.getDataRange().getValues().find(r => r[0] === n)[1] === '見積書') f();",
            "message": "Logger.log(n + '見積書'); g('見積書');",
            "own function": "const g = (x, label) => { o.getSheetByName(x); Logger.log(label); }; g('q', '見積書');",
        }.items():
            with self.subTest(name):
                self.assertIn("見積書", self.full(f"function f() {{ {o} {body} }}")[0].text)

    def test_a_local_name_never_borrows_the_book_of_an_outer_constant(self):
        head = f"const ID = '{BOUND}';\n"
        read = "SpreadsheetApp.openById(ID).getSheetByName('顧客台帳');"
        for name, source in {
            "parameter": f"{head}function f(ID) {{ {read} }}",
            "local without a value": f"{head}function f() {{ let ID; ID = g(); {read} }}",
            "loop assignment": f"let ID = '{BOUND}'; function f() {{ for (ID of ['{MASTER}']) {read} }}",
            "added text": f"let ID = '{BOUND}'; ID += 'x'; {read}",
            "added to a list": f"const L = ['{BOUND}']; L.push('{MASTER}'); const [ID] = L; {read}",
            "merged into an object": f"const C = {{}}; Object.assign(C, {{ID: g()}}); const {{ID}} = C; {read}",
            "destructured": f"{head}function f(o) {{ const {{ID}} = o; {read} }}",
            "assigned in a page": {"Code.gs": f"var ID = '{BOUND}'; {read}", "P.html": f"<? ID = '{MASTER}'; ?>"},
            "own service": f"function f(SpreadsheetApp) {{ {head} {read} }}",
            "own global service": f"const SpreadsheetApp = lib; {head} {read}",
            **{
                f"changed by {how}": f"const C = {{ID: '{BOUND}'}}; {code} SpreadsheetApp.openById(C.ID).getSheetByName('顧客台帳');"
                for how, code in changed_through_another_name(MASTER).items()
            },
            "callback named e": "rows.forEach(e => e.range.getSheet().getParent().getSheetByName('顧客台帳'));",
            "local named event": "function f() { const event = g(); event.source.getSheetByName('顧客台帳'); }",
            "second parameter": "function f(a, e) { e.source.getSheetByName('顧客台帳'); }",
        }.items():
            with self.subTest(name):
                result = self.full(source)[0]
                self.assertIsNotNone(result.text, result.reason)
                self.assertNotIn("顧客台帳", result.text)
        for name, source in {
            "inner constant": f"const ID = '{MASTER}'; function f() {{ const ID = '{BOUND}'; {read} }}",
            "event": "function onEdit(e) { const s = e.range.getSheet(); if (s.getName() === '顧客台帳') f(); }",
            "same name elsewhere": f"{head}function g(ID) {{}} function f() {{ {read} }}",
            "only read": f"const C = {{ID: '{BOUND}'}}; const a = C; g(a.ID); const {{ID}} = a; {read}",
            "copy changed": f"const C = {{ID: '{BOUND}'}}; const a = {{...C}}; a.ID = '{MASTER}'; const {{ID}} = C; {read}",
        }.items():
            with self.subTest(name):
                self.assertIn("顧客台帳", self.full(source)[0].text)

    def test_page_scripts_are_code_whatever_the_spelling_of_their_type(self):
        body = f"SpreadsheetApp.openById('{MASTER}').getSheetByName('顧客台帳');"
        for kind in ("", 'type="text/javascript; charset=utf-8"', 'type="Application/JavaScript"', 'type=" module "'):
            with self.subTest(kind):
                result = self.full(f"<html><script {kind}>{body}</script></html>", "Page.html")[0]
                self.assertIsNotNone(result.text, result.reason)
                self.assertNotIn(MASTER, result.text)
                self.assertNotIn("顧客台帳", result.text)

    def test_credentials_split_in_templates_or_written_in_capitals_are_hidden(self):
        for name, source, secret in (
            ("template", "const a = `xoxb-${'471147114711'}-${'QwErTyUiOp'}`;", "QwErTyUiOp"),
            ("template and constant", "const P = 'xoxb-'; const a = `${P}471147114711-QwErTyUiOp`;", "QwErTyUiOp"),
            ("template in a sum", "const a = 'https://x.example/?api_key=' + `${'k3yS3'}`;", "k3yS3"),
            ("scheme in capitals", "const a = 'HTTPS://hooks.slack.com/services/T0SYNTH/B0/x';", "T0SYNTH"),
            ("user in capitals", "const a = 'see HTTP://user:hunter2@example.test/';", "hunter2"),
        ):
            for mode in ("full", "limited"):
                with self.subTest(name, mode=mode):
                    self.assertNotIn(secret, processed(mode, files={"Code.gs": source})["Code.gs"].text)
        # An address built from constants is not a credential.
        source = f"const ID = '{BOUND}'; const a = `https://docs.google.com/spreadsheets/d/${{ID}}/export?gid=0`;"
        self.assertIn("/export?gid=0", self.full(source)[0].text)

    def test_deep_or_costly_files_are_withheld_and_repeated_definitions_stay_fast(self):
        deep = '{"a":' * 1000 + "1" + "}" * 1000
        self.assertIsNone(self.full(deep, "appsscript.json")[0].text)
        steps = "\n".join(f"let v{i + 1} = v{i} + 'a';" + f" v{i + 1} = v{i} + 'a';" * 30 for i in range(40))
        with patch.object(gas_scope, "MAX_VISITS", 200_000):  # following each definition anew would take 31**40
            result = self.full(f"let v0 = 'x';\n{steps}\nSpreadsheetApp.openById(v40);")[0]
        self.assertIsNotNone(result.text, result.reason)

    def test_a_folder_id_is_not_offered_as_a_spreadsheet(self):
        context = gas_redact.Context(Pseudonyms(b"k" * 32), "full", BOUND, {BOUND})
        result = gas_redact.process({"Code.gs": f'DriveApp.getFolderById("{MASTER}");\n'}, context)[0]
        self.assertIn("〈ファイルID_", result.text)
        self.assertNotIn(MASTER, context.seen)

    def test_html_scriptlets_survive_in_links_and_limited_styles(self):
        page = (
            "<html><head><style>.x { color: red; }<?= cssClass ?></style></head>"
            '<body><a href="https://example.invalid/sheet/<?= rowId ?>">続き</a></body></html>\n'
        )
        for mode in ("limited", "full"):
            with self.subTest(mode=mode):
                result = processed(mode, files={"Page.html": page})["Page.html"]
                self.assertIsNotNone(result.text, result.reason)
                self.assertIn("<?= cssClass ?>", result.text)
                self.assertIn("<?= rowId ?>", result.text)
                self.assertNotIn("__spsheet_scriptlet_", result.text)

    def test_html_scriptlet_split_secrets_are_hidden_as_a_whole(self):
        page = (
            '<html><body><a href="https://example.invalid/sheet?tok<?= x ?>en=synthetic-secret-value">続き</a>'
            '<span data-note="Bearer abc<?= x ?>defghijklmnopqrstuvwxyz0123456789">メモ</span></body></html>\n'
        )
        for mode in ("full", "limited"):
            with self.subTest(mode=mode):
                result = processed(mode, files={"Page.html": page})["Page.html"]
                self.assertIsNotNone(result.text, result.reason)
                self.assertNotIn("synthetic-secret-value", result.text)
                self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789", result.text)
                self.assertNotIn("example.invalid", result.text)
                self.assertIn("<?= x ?>", result.text)

    def test_html_limited_style_line_count_matches_the_original(self):
        page = "<html><head><style>\n.x { color: red; }\n<?=\n  cssClass\n?>\n</style></head><body>本文</body></html>\n"
        for mode in ("limited", "full"):
            with self.subTest(mode=mode):
                result = processed(mode, files={"Page.html": page})["Page.html"]
                self.assertIsNotNone(result.text, result.reason)
                self.assertEqual(result.text.count("\n"), page.count("\n"))
                self.assertNotIn("__spsheet_scriptlet_", result.text)

    def test_gas_review_find_reaches_past_limit_and_resets_on_file_switch(self):
        import tkinter as tk

        root = tk_root()

        def close():
            try:
                root.destroy()
            except tk.TclError:
                pass

        self.addCleanup(close)
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        names = cell_exports.project_pseudonyms(self.project)
        many = "\n".join(f"const v{i} = {i}; // tok" for i in range(1001)) + "\n"
        # Use full mode so comments containing 'tok' stay disclosed in the preview.
        self.place(folder, {"a_many.gs": many, "b_other.gs": "const tok = 1;\n"})
        app = gas.GasReview(root, self.project, BOUND, names)
        app.choice.set("full")
        app._on_level_change()
        app.files.selection_clear(0, "end")
        app.files.selection_set(0)
        app.show()
        app.find_text.set("tok")
        self.assertEqual(len(app.preview.tag_ranges("found")) // 2, gas._FIND_LIMIT)
        self.assertIn("以上", app.find_status.cget("text"))
        for _ in range(1000):
            app.find(advance=True)
        self.assertEqual(app._find_state.position, 1000)
        self.assertFalse(app._find_state.wrapped)
        app.find(advance=True)
        self.assertEqual(app._find_state.position, 1001)
        self.assertFalse(app._find_state.wrapped)
        cur = app.preview.tag_ranges("found_current")
        self.assertEqual(len(cur), 2)
        self.assertEqual(str(cur[0]).split(".")[0], "1001")
        # Advancing past the 1,001st match wraps to the first match and notifies.
        app.find(advance=True)
        self.assertEqual(app._find_state.position, 1)
        self.assertTrue(app._find_state.wrapped)
        self.assertIn("先頭に戻りました", app.find_status.cget("text"))
        # Switching files resets the search cursor.
        app.files.selection_clear(0, "end")
        app.files.selection_set(1)
        app.show()
        self.assertEqual(app._find_state.position, 0)
        self.assertEqual(len(app.preview.tag_ranges("found_current")), 0)
        app.find(advance=True)
        self.assertEqual(app._find_state.position, 1)
        self.assertEqual(str(app.preview.tag_ranges("found_current")[0]).split(".")[0], "1")

    def test_gas_review_close_confirm_and_post_share(self):
        import tkinter as tk

        root = tk_root()

        def close():
            try:
                root.destroy()
            except tk.TclError:
                pass

        self.addCleanup(close)
        folder = gas.ensure_folder(self.project, BOUND, "売上")
        names = cell_exports.project_pseudonyms(self.project)
        self.place(folder, {"Code.gs": CODE})
        app = gas.GasReview(root, self.project, BOUND, names)
        app.choice.set("full")
        app.feedback.entry.insert(0, "確認メモ")
        with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
            app.close()
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(ask.call_args.kwargs["default"], "cancel")
        self.assertIn("選択の変更", ask.call_args.args[1])
        self.assertIn("AIへのメッセージ", ask.call_args.args[1])
        self.assertEqual(app.choice.get(), "full")
        self.assertEqual(app.feedback.entry.get(), "確認メモ")
        # Once share() succeeds, close() asks nothing.
        app.result = app.bundle
        with patch("tkinter.messagebox.askokcancel") as ask:
            app.close()
        ask.assert_not_called()

    def test_non_gui_gas_modules_import_without_tkinter_or_pygments(self):
        roots = Path(__file__).resolve().parent.parent
        sources = [roots / "packages" / name / "src" for name in ("spsheet-core", "spsheet-read", "spsheet-write")]
        script = (
            "import sys\n"
            "sys.modules['tkinter'] = None\n"
            "sys.modules['pygments'] = None\n"
            "import spsheet_get.gas as read_gas\n"
            "import spsheet_write.gas as write_gas\n"
            "assert callable(read_gas.publish) and callable(read_gas.verified_contents)\n"
            "assert callable(write_gas.Change) and callable(write_gas.process)\n"
            "print('ok')\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(str(path) for path in sources)
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run(
                [sys.executable, "-P", "-c", script],
                cwd=temporary,
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ok", result.stdout)


class HookTest(unittest.TestCase):
    def test_ai_reads_but_never_writes_shared_sources(self):
        with patch.dict(os.environ, {"SPSHEET_GUARD_DEV": "", "SPSHEET_WRITE_KEY": ""}):
            read_event = {
                "tool_name": "Read",
                "tool_input": {"file_path": "projects/a/sources/spreadsheet-1/gas/Code.gs"},
            }
            self.assertIsNone(guard.inspect_event(read_event))
            write_event = {
                "tool_name": "Write",
                "tool_input": {"file_path": "projects/a/sources/x/gas/Code.gs", "content": ""},
            }
            self.assertIn("sources/", guard.inspect_event(write_event))
            private = {
                "tool_name": "Read",
                "tool_input": {"file_path": str(Path.home() / ".spsheet-auto/sources/a/gas/Code.gs")},
            }
            self.assertIsNotNone(guard.inspect_event(private))

    def test_copy_sources_preserves_existing_file_on_create_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "demo"
            drop = root / "drop"
            gas_dir = drop / "gas"
            src_dir = root / "src"
            gas_dir.mkdir(parents=True)
            src_dir.mkdir()
            source = src_dir / "Code.gs"
            source.write_text("new", encoding="utf-8")
            existing = gas_dir / "Code.gs"
            existing.write_text("existing", encoding="utf-8")
            review = gas.GasReview.__new__(gas.GasReview)
            review.project = proj
            review.bundle = SimpleNamespace(folder=drop)
            review.root = None
            review.reload = lambda: None
            with (
                patch.object(gas, "_drop_gas_folder", return_value=gas_dir),
                patch.object(gas, "_drop_target", return_value=existing),
                patch.object(Path, "exists", return_value=False),  # simulate race past pre-check
                patch("tkinter.messagebox.showerror"),
            ):
                review._copy_sources([source])
            self.assertEqual(existing.read_text(encoding="utf-8"), "existing")

    def test_gas_rejection_needs_confirmation_before_anything_is_sent(self):
        for answer, result in ((False, None), (True, gas.REJECTED)):
            with self.subTest(answer=answer):
                review = gas.GasReview.__new__(gas.GasReview)
                review.root, review.shell, review.result = Mock(), None, None
                review.feedback = Mock(commit=Mock(return_value=True))
                with patch("tkinter.messagebox.askyesno", return_value=answer) as ask:
                    review.reject()
                self.assertEqual(ask.call_args.kwargs["default"], "no")
                self.assertEqual(review.feedback.commit.called, answer)
                self.assertIs(review.result, result)

    def test_gas_review_escape_yields_to_modal_child(self):
        calls = []
        review = gas.GasReview.__new__(gas.GasReview)
        review.close = lambda: calls.append("close")
        review.shell = SimpleNamespace(_modal_child_open=lambda: True)
        review._escape()
        self.assertEqual(calls, [])  # the child owns Escape; this screen stays open
        review.shell = SimpleNamespace(_modal_child_open=lambda: False)
        review._escape()
        self.assertEqual(calls, ["close"])

    @unittest.skipUnless(os.environ.get("SPSHEET_RUN_GUI_TESTS") == "1", "GUI tests disabled")
    def test_pasted_source_rejects_a_bad_name_and_never_replaces_a_file(self):
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, widgets

        helper = OfflineProject()
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        root = tk.Tk()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        folder = gas.ensure_folder(helper.project, BOUND, "売上")
        (folder / "gas" / "Existing.gs").write_text(CODE, encoding="utf-8")
        app = gas.GasReview(root, helper.project, BOUND, cell_exports.project_pseudonyms(helper.project))
        app.reload()
        app.paste_source()
        pump(root, 4)
        dialog = next(w for w in root.winfo_children() if w.winfo_class() == "Toplevel")
        entry = next(w for w in widgets(dialog) if isinstance(w, ttk.Entry))
        with patch("tkinter.messagebox.showerror") as error_box:
            entry.delete(0, "end")
            entry.insert(0, "bad.txt")
            find_named(dialog, "add").invoke()
            self.assertEqual(error_box.call_count, 1)
            entry.delete(0, "end")
            entry.insert(0, "Existing.gs")
            find_named(dialog, "add").invoke()
            self.assertEqual(error_box.call_count, 2)
        self.assertEqual((folder / "gas" / "Existing.gs").read_text(encoding="utf-8"), CODE)
        dialog.destroy()

    def test_gas_share_unsaved_items(self):
        self.assertEqual(
            gas.gas_share_unsaved_items(bundle_present=True, choice="limited", excluded=(), shared_names=("a.gs",)), ()
        )
        self.assertEqual(
            gas.gas_share_unsaved_items(bundle_present=True, choice="full", excluded=(), shared_names=("a.gs",)),
            ("選択の変更",),
        )
        self.assertEqual(
            gas.gas_share_unsaved_items(
                bundle_present=True, choice="limited", excluded=("a.gs",), shared_names=("a.gs",)
            ),
            ("選択の変更",),
        )
        # Excluding a name that is not currently shared does not count as changed.
        self.assertEqual(
            gas.gas_share_unsaved_items(
                bundle_present=True, choice="limited", excluded=("gone.gs",), shared_names=("a.gs",)
            ),
            (),
        )
        self.assertEqual(
            gas.gas_share_unsaved_items(
                bundle_present=True, choice="limited", selected_books=("b1", "b2"), initial_books=("b1",)
            ),
            ("選択の変更",),
        )
        self.assertEqual(
            gas.gas_share_unsaved_items(
                bundle_present=False, choice="full", feedback_texts=("メモ",), feedback_sent=False
            ),
            ("AIへのメッセージ",),
        )
        self.assertEqual(
            gas.gas_share_unsaved_items(
                bundle_present=False, choice="full", feedback_texts=("メモ",), feedback_sent=True
            ),
            (),
        )

    def test_preview_find_state_reaches_end_for_boundary_counts(self):
        def make_finder(text):
            low = text.lower()

            def find_from(needle, start):
                pos = 0 if start is None else start
                idx = low.find(needle.lower(), pos)
                if idx < 0:
                    return None
                return (idx, idx + len(needle))

            return find_from

        for count in (0, 1, 999, 1000, 1001, 1005):
            with self.subTest(count=count):
                text = " ".join(["needle"] * count)
                finder = make_finder(text)
                state = gas._PreviewFindState(limit=1000)
                highlights = state.scan("NEEDLE", finder)
                self.assertEqual(len(highlights), min(count, 1000))
                if count == 0:
                    self.assertEqual(state.status_text(), "見つかりません")
                    self.assertIsNone(state.advance("NEEDLE", finder))
                    continue
                if count <= 1000:
                    self.assertFalse(state.has_more)
                    self.assertEqual(state.status_text(), f"{count} 件")
                else:
                    self.assertTrue(state.has_more)
                    self.assertEqual(state.status_text(), "1000 件以上")
                seen_spans = []
                for step in range(1, count + 1):
                    span = state.advance("NEEDLE", finder)
                    self.assertIsNotNone(span)
                    self.assertFalse(state.wrapped)
                    self.assertEqual(state.position, step)
                    seen_spans.append(span)
                self.assertEqual(len(set(seen_spans)), count)
                # Next advance wraps from end back to the first match and notifies.
                wrapped_span = state.advance("NEEDLE", finder)
                self.assertEqual(wrapped_span, seen_spans[0])
                self.assertEqual(state.position, 1)
                self.assertTrue(state.wrapped)
                self.assertEqual(state.total, count)
                self.assertIn("先頭に戻りました", state.status_text())
                # Reset clears state completely.
                state.reset()
                self.assertEqual((state.position, state.current_span, state.known_count), (0, None, 0))


if __name__ == "__main__":
    unittest.main()
