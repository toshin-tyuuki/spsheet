"""Changes to Apps Script originals proposed against the shared copy. Synthetic sources only."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core import access, projects
from spsheet_get import cell_exports, cli as read, gas as share
from spsheet_write import cli as write, gas
from spsheet_write.changes import ReviewError

BOUND = "1BoundSheetIdAbCdEfGhIjKlMnOpQrStUvWxYz012"
SLACK = "xoxb-" + "4711" * 3 + "-" + "8642" * 3 + "-QwErTyUiOpAsDfGh"
CODE = f"""// 担当 山田の通知
const SLACK_TOKEN = '{SLACK}';
const SHEET = '売上明細';
const TEAM = 'tokyoSales';

function report() {{
  const sheet = SpreadsheetApp.getActiveSpreadsheet().getSheetByName(SHEET);
  const rows = sheet.getRange('A2:F').getValues();
  UrlFetchApp.fetch('https://hooks.slack.com/services/T0/B0/' + 'Zx9Zx9Zx9Zx9Zx9Zx9Zx9Zx9', {{headers: {{Authorization: 'Bearer ' + SLACK_TOKEN}}}});
  return rows.filter(r => r[2] === '完了');
}}
"""
UTIL = "function util() {\n  return 1;\n}\n"
HTML = "<html><body><h1>社外秘</h1></body></html>\n"
CANARIES = (SLACK, "山田", "売上明細", "完了", "T0/B0", "Zx9Zx9", "tokyoSales")


class GasChangeTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(folder))
        self.home = folder / "executor-home"
        self.enterContext(patch.object(access, "home", return_value=self.home))
        self.enterContext(patch.object(access.protection, "warning", return_value=None))
        self.project = projects.project("合成案件", create=True)
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.drop = share.ensure_folder(self.project, BOUND, "合成ブック")
        self.place({"Code.gs": CODE, "lib/Util.gs": UTIL, "index.html": HTML})
        self.share()
        self.names = cell_exports.project_pseudonyms(self.project)
        self.label = self.names.spreadsheet(BOUND)[1:-1]
        self.shared = self.project / "sources" / self.label / "gas"
        self.plans = 0

    def place(self, files):
        for name, body in files.items():
            path = self.drop / "gas" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body) if isinstance(body, bytes) else path.write_text(body, encoding="utf-8", newline="\n")

    def original(self, name="Code.gs"):
        return (self.drop / "gas" / name).read_bytes()

    def share(self, disclosure="limited"):
        def review(project, sid, maximum, pseudonyms, full_books=None, **_):
            return share.prepare(project, sid, disclosure, pseudonyms, full_books)
        with patch.object(share, "review", side_effect=review):
            self.assertEqual(read.main(["request", "gas", "--project", self.project.name, "--id", BOUND]), 0,
                             self.err.getvalue())

    def shared_text(self, name="Code.gs"):
        return (self.shared / name).read_text(encoding="utf-8")

    def plan(self, edits, gas_label=None):
        """What the AI does: a draft in changes/ and spsheet-write plan."""
        self.plans += 1
        draft = self.project / "changes" / f"draft{self.plans}.json"
        draft.write_text(json.dumps({"gas": gas_label or self.label, "purpose": "合成の変更", "edits": edits},
                                    ensure_ascii=False), encoding="utf-8")
        name = f"change{self.plans}.plan.json"
        code = write.main(["plan", "--project", self.project.name, "--changes", draft.name, "-o", name])
        self.assertEqual(code, 0, self.err.getvalue())
        return self.project / "changes" / name

    def apply(self, path, choose=None, reshare=True):
        """What the person does: spsheet-write apply, choosing edits in the window."""
        seen = {}

        def review(change, on_apply, _on_failure=None):
            seen["change"] = change
            numbers = {e.number for e in change.edits} if choose is None else choose(change)
            if numbers:
                seen["message"] = on_apply(change.compose(numbers), reshare)
        with patch.object(gas, "review", side_effect=review):
            code = write.main(["apply", str(path)])
        return code, seen

    def history(self):
        store = access.Store(self.home / "history.sqlite")
        self.addCleanup(store.db.close)
        return store

    def assert_no_leak(self):
        visible = self.out.getvalue() + self.err.getvalue()
        visible += "".join(p.read_text(encoding="utf-8") for p in (self.project / "sources").rglob("*") if p.is_file())
        log = self.home / "errors.log"
        visible += log.read_text(encoding="utf-8") if log.exists() else ""
        for value in CANARIES:
            self.assertNotIn(value, visible)

    def test_an_edit_reaches_the_original_and_keeps_hidden_values(self):
        text = self.shared_text()
        sheet_line = next(line for line in text.splitlines() if "const SHEET" in line)
        label = sheet_line.split("'")[1]  # the redacted tab name
        path = self.plan([
            {"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
            {"file": "Code.gs", "old": "  return rows.filter",
             "new": f"  SpreadsheetApp.getActive().getSheetByName('{label}').activate();\n  return rows.filter"},
            {"file": "lib/New.gs", "new": "function added() {\n  return 2;\n}\n"},
        ])
        self.assertNotIn(SLACK, path.read_text(encoding="utf-8"))
        code, seen = self.apply(path)
        self.assertEqual(code, 0, self.err.getvalue())
        result = self.original().decode("utf-8")
        self.assertEqual(result, CODE.replace("A2:F", "A2:G").replace(
            "  return rows.filter",
            "  SpreadsheetApp.getActive().getSheetByName('売上明細').activate();\n  return rows.filter"))
        self.assertEqual(self.original("lib/New.gs").decode(), "function added() {\n  return 2;\n}\n")
        self.assertEqual(seen["change"].edits[1].substitutions, [(label, "売上明細")])
        backups = list((self.drop / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "gas" / "Code.gs").read_text(encoding="utf-8"), CODE)
        self.assertFalse((backups[0] / "new").exists())
        # Re-shared with the same labels as before and as the Sheets structure.
        self.assertIn("getRange('A2:G')", self.shared_text())
        self.assertIn(f"getSheetByName('{label}').activate()", self.shared_text())
        self.assertIn("function added()", self.shared_text("lib/New.gs"))
        self.assertTrue(self.history().history()[0][2].startswith("確認して適用"))
        self.assertIn("再共有しました", self.out.getvalue())
        self.assert_no_leak()
        # The same plan is not applied twice; a plan against the new release applies.
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("受付済み", self.out.getvalue())
        second = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 3;"}])
        self.assertEqual(self.apply(second)[0], 0, self.out.getvalue())
        self.assertIn(b"return 3;", self.original("lib/Util.gs"))

    def test_line_endings_and_byte_order_mark_are_kept(self):
        self.place({"lib/Util.gs": b"\xef\xbb\xbf" + UTIL.replace("\n", "\r\n").encode()})
        self.share()
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 1 + 1;"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs"),
                         b"\xef\xbb\xbf" + UTIL.replace("1;", "1 + 1;").replace("\n", "\r\n").encode())

    def test_stale_and_changed_originals_are_refused(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        self.place({"lib/Util.gs": UTIL.replace("1", "5")})
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("原本が変更", self.out.getvalue())
        self.assertIn(b"return 5;", self.original("lib/Util.gs"))
        # A lowered limit makes the redaction differ from the detailed copy the AI saw.
        self.place({"lib/Util.gs": UTIL})
        store = self.history()
        store.update(BOUND, {}, disclosure="full")
        self.share("full")
        self.assertIn("売上明細", self.shared_text())
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        store.update(BOUND, {}, disclosure="limited")
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("再現できません", self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertEqual(self.history().history()[0][2], "適用前に停止")

    def test_a_structure_read_after_sharing_stops_the_change_and_names_the_cause(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        self.assertIn("〈未解決シート_", self.shared_text())
        # A structure read after the share learns the tab, so the label of '売上明細' changes.
        names = cell_exports.project_pseudonyms(self.project)
        names.remember(BOUND, {"sheets": [{"sheet_id": 7, "name": "売上明細"}]})
        cell_exports.save_index(self.project, names)
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("構造を再取得", self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertEqual(self.history().history()[0][2], "適用前に停止")
        self.assert_no_leak()

    def test_edits_that_cannot_be_placed_exactly_are_refused(self):
        text = self.shared_text()
        self.assertIn("'〈秘密〉'", text)
        cases = [
            ({"file": "Code.gs", "old": "TOKEN = '〈秘密〉'", "new": "TOKEN = '〈秘密〉x'"}, "一部だけ"),
            ({"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('〈秘密〉')"}, "置き換えられません"),
            ({"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('シート_0123456789abcdef0123')"}, "置き換えられません"),
            ({"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:F'"}, "解析できません"),
        ]
        for edit, message in cases:
            with self.subTest(message=message):
                code, seen = self.apply(self.plan([edit]))
                self.assertEqual(self.original().decode(), CODE)
                self.assertIn(message, self.out.getvalue() + seen.get("message", ""))
        self.assert_no_leak()

    def test_compose_refuses_a_selection_that_does_not_parse(self):
        path = self.plan([
            {"file": "lib/Util.gs", "old": "function util() {", "new": "function util() {\n  if (x) {"},
            {"file": "lib/Util.gs", "old": "  return 1;\n}", "new": "  return 1;\n  }\n}"},
        ])

        refused = []

        def first_only(change):
            try:
                change.compose({1})
            except ReviewError as exc:
                refused.append(str(exc))
            return set()
        self.assertEqual(self.apply(path, first_only)[0], 1, self.out.getvalue())
        self.assertEqual(len(refused), 1, self.out.getvalue())
        self.assertIn("解析できません", refused[0])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertEqual(self.history().history()[0][2], "見送り")

    def test_invalid_drafts_are_refused_by_plan(self):
        drafts = [
            [{"file": "Code.gs", "old": "'", "new": '"'}],                         # not unique
            [{"file": "../Code.gs", "old": "report", "new": "run"}],              # path
            [{"file": "index.html", "old": "<html>", "new": "<html lang=ja>"}],   # rebuilt by redaction
            [{"file": "appsscript.json", "new": "{}"}],
            [{"file": "lib/Util.gs", "new": "function x() {}"}],                  # exists
            [{"file": "Code.gs", "old": "report", "new": "run"}, {"file": "Code.gs", "old": "report()", "new": "x"}],
        ]
        for number, edits in enumerate(drafts):
            with self.subTest(number=number):
                draft = self.project / "changes" / f"bad{number}.json"
                draft.write_text(json.dumps({"gas": self.label, "purpose": "x", "edits": edits}), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    write.main(["plan", "--project", self.project.name, "--changes", draft.name, "-o", f"bad{number}.plan.json"])
                self.assertFalse((self.project / "changes" / f"bad{number}.plan.json").exists())

    def test_declining_prohibiting_or_revoking_changes_nothing(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        self.assertEqual(self.apply(path, lambda change: set())[0], 1)
        self.assertEqual(self.history().history()[0][2], "見送り")
        self.assertEqual(self.apply(path)[0], 1)  # the AI cannot resend a declined change
        self.assertIn("受付済み", self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        store = self.history()

        def revoke(change):
            store.update(BOUND, {"gas_edit": ("禁止", 0)})
            return {1}
        with patch.object(gas, "review", side_effect=lambda change, on_apply, _on_failure=None: on_apply(change.compose(revoke(change)), False)):
            self.assertEqual(write.main(["retry", str(path)]), 1)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        other = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 4;"}])
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(write.main(["apply", str(other)]), 1)
        self.assertEqual(self.history().history()[0][2], "禁止")
        with self.assertRaises(ValueError):
            store.update(BOUND, {"gas_edit": ("許可", 0)})

    def test_a_failed_replace_puts_every_file_back(self):
        path = self.plan([{"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
                          {"file": "extra/New.gs", "new": "function added() {}\n"},
                          {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        real = os.replace
        calls = []

        def fail_last(source, target):
            calls.append(Path(target).name)
            backup = next((self.drop / "backups").iterdir())
            # Kept before anything is replaced: the previous bytes and what a person must undo.
            self.assertEqual((backup / "gas" / "Code.gs").read_text(encoding="utf-8"), CODE)
            self.assertEqual(json.loads((backup / "changes.json").read_text(encoding="utf-8")),
                             {"modified": ["Code.gs", "lib/Util.gs"], "added": ["extra/New.gs"]})
            if len(calls) == 3:
                raise OSError("synthetic " + SLACK)
            return real(source, target)
        with patch.object(gas.os, "replace", side_effect=fail_last):
            code, seen = self.apply(path)
        self.assertEqual(code, 1)
        self.assertIn("変更前の状態に戻しました", seen["message"])
        self.assertEqual(self.original().decode(), CODE)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertFalse((self.drop / "gas" / "extra").exists())
        self.assert_no_leak()

    def test_an_interrupted_apply_is_not_retried_by_the_ai(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        with patch.object(gas.Change, "apply", side_effect=RuntimeError("synthetic")):
            self.assertEqual(self.apply(path)[0], 3)
        self.assertEqual(self.history().history()[0][2], "結果未確認")
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("受付済み", self.out.getvalue())
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(write.main(["retry", str(path)]), 1)

    def test_receiver_runs_the_same_change(self):
        from spsheet_auto import server
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        proposal = write.load_plan(path)
        with patch.object(gas, "review", side_effect=lambda change, on_apply, _on_failure=None: on_apply(change.compose({1}), True)):
            code, message = server.dispatch({"write": asdict(proposal), "review": True, "project": self.project.name})
        self.assertEqual(code, 0, message)
        self.assertIn("lib/Util.gs", message)
        self.assertIn(b"return 2;", self.original("lib/Util.gs"))
        for value in CANARIES:
            self.assertNotIn(value, message)

    def label_of(self, constant):
        line = next(line for line in self.shared_text().splitlines() if f"const {constant} " in line)
        return line.split("'")[1]

    def test_a_change_never_makes_a_hidden_value_visible_when_shared_again(self):
        team = self.label_of("TEAM")
        cases = [
            # Directly: a label moved where the redaction keeps text.
            {"file": "Code.gs", "old": "  return rows.filter",
             "new": f"  PropertiesService.getScriptProperties().getProperty('{team}');\n  return rows.filter"},
            # Indirectly: an existing hidden constant given a role whose text the redaction keeps.
            {"file": "Code.gs", "old": "  return rows.filter",
             "new": "  PropertiesService.getScriptProperties().getProperty(TEAM);\n  return rows.filter"},
            {"file": "lib/Use.gs", "new": "function use() {\n  return ScriptApp.newTrigger(TEAM);\n}\n"},
        ]
        for edit in cases:
            with self.subTest(edit=edit["new"][:40]):
                seen = {}

                def review(change, on_apply, _on_failure=None):
                    try:
                        change.compose({1})
                    except ReviewError as exc:
                        seen["error"] = str(exc)
                with patch.object(gas, "review", side_effect=review):
                    self.assertEqual(write.main(["apply", str(self.plan([edit]))]), 1)
                self.assertIn("AIに見える", seen.get("error", ""))
                self.assertEqual(self.original().decode(), CODE)
        # Kept inside a string where the redaction hides it again, the same label is fine.
        path = self.plan([{"file": "Code.gs", "old": "  return rows.filter",
                           "new": f"  Logger.log('{team}');\n  return rows.filter"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn("Logger.log('tokyoSales')", self.original().decode())
        self.assertIn(f"Logger.log('{team}')", self.shared_text())
        self.assert_no_leak()

    def test_partial_or_relocated_reveals_are_refused(self):
        self.place({"lib/Extra.gs": "const NOTE = 'Sales!B2';\nconst OWNER = 'osakaTeam';\nfunction extra(sheet) {\n"
                                    "  return PropertiesService.getScriptProperties().getProperty('osakaTeam');\n}\n"})
        self.share()
        self.assertNotIn("Sales", self.shared_text("lib/Extra.gs"))
        cases = [
            # Part of a hidden value becomes visible: the cell of 'Sales!B2' once it is used as a range.
            {"file": "lib/Extra.gs", "old": "  return PropertiesService",
             "new": "  sheet.getRange(NOTE);\n  return PropertiesService"},
            # The value was visible elsewhere; moving it shows which hidden constant holds it.
            {"file": "lib/Extra.gs", "old": "getProperty('osakaTeam')", "new": "getProperty(OWNER)"},
        ]
        for edit in cases:
            with self.subTest(edit=edit["new"][:30]):
                seen = {}

                def review(change, on_apply, _on_failure=None):
                    try:
                        change.compose({1})
                    except ReviewError as exc:
                        seen["error"] = str(exc)
                with patch.object(gas, "review", side_effect=review):
                    self.assertEqual(write.main(["apply", str(self.plan([edit]))]), 1)
                self.assertIn("AIに見える", seen.get("error", ""))

    def test_values_that_cannot_be_restored_are_shown_to_the_person_not_answered_to_the_ai(self):
        team = self.label_of("TEAM")
        path = self.plan([
            {"file": "lib/Util.gs", "old": "return 1;", "new": "return '〈秘密〉';"},
            {"file": "lib/Util.gs", "old": "function util() {", "new": f"function util() {{\n  Logger.log('{team}');"},
        ])
        seen = {}

        def review(change, on_apply, _on_failure=None):
            seen["problems"] = [edit.problem for edit in change.edits]
            try:
                change.compose({1})
            except ReviewError:
                seen["refused"] = True
            seen["message"] = on_apply(change.compose({2}), False)
        with patch.object(gas, "review", side_effect=review):
            self.assertEqual(write.main(["apply", str(path)]), 0, self.out.getvalue())
        self.assertTrue(seen["refused"])
        self.assertIsNotNone(seen["problems"][0])
        self.assertIsNone(seen["problems"][1])
        self.assertIn("Logger.log('tokyoSales')", self.original("lib/Util.gs").decode())
        self.assertNotIn("秘密", self.out.getvalue())

    def test_deleting_a_hidden_credential_is_pointed_out(self):
        path = self.plan([{"file": "Code.gs", "old": "const SLACK_TOKEN = '〈秘密〉';\n", "new": ""}])
        code, seen = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue())
        edit = seen["change"].edits[0]
        self.assertEqual((edit.hidden_removed, edit.secrets_removed), (1, 1))
        self.assertNotIn(SLACK, self.original().decode())

    def test_edits_meeting_at_one_point_keep_their_order(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "1;", "new": "1; a();"},
                          {"file": "lib/Util.gs", "old": "\n}", "new": " b();\n}"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn(b"return 1; a(); b();\n}", self.original("lib/Util.gs"))

    def test_resharing_publishes_what_was_checked(self):
        before = self.shared_text("lib/Util.gs")
        # The checked redaction is published as it is: nothing is redacted again.
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        with patch.object(share, "prepare", side_effect=AssertionError):
            self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn("return 2;", self.shared_text("lib/Util.gs"))
        # An original changed between the check and the share: applied, but not shared.
        real_apply = gas.Change.apply

        def apply_then_edit(change, changed):
            backup = real_apply(change, changed)
            self.place({"Code.gs": CODE.replace("'tokyoSales'", "'secondTeam'") + "// tokyoSales\n"})
            return backup
        path = self.plan([{"file": "lib/Util.gs", "old": "return 2;", "new": "return 3;"}])
        with patch.object(gas.Change, "apply", apply_then_edit):
            self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn(b"return 3;", self.original("lib/Util.gs"))
        self.assertIn("return 2;", self.shared_text("lib/Util.gs"))
        self.assertIn("確認して適用　lib/Util.gs　再共有できませんでした", self.out.getvalue())
        self.assertNotEqual(before, self.shared_text("lib/Util.gs"))
        self.assert_no_leak()

    def test_a_limit_lowered_after_the_check_stops_resharing(self):
        store = self.history()
        store.update(BOUND, {}, disclosure="full")
        self.share("full")
        before = self.shared_text()
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])

        def review(change, on_apply, _on_failure=None):
            changed = change.compose({1})
            store.update(BOUND, {}, disclosure="limited")
            on_apply(changed, True)
        with patch.object(gas, "review", side_effect=review):
            self.assertEqual(write.main(["apply", str(path)]), 0, self.out.getvalue())
        self.assertIn(b"return 2;", self.original("lib/Util.gs"))
        self.assertEqual(self.shared_text(), before)
        self.assertIn("再共有できませんでした", self.out.getvalue())

    def test_resharing_needs_the_share_permission(self):
        self.history().update(BOUND, {"gas": ("禁止", 0)})
        before = self.shared_text("lib/Util.gs")
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn(b"return 2;", self.original("lib/Util.gs"))
        self.assertEqual(self.shared_text("lib/Util.gs"), before)
        self.assertIn("再共有できませんでした", self.out.getvalue())

    def test_window_applies_only_the_checked_edits(self):
        import tkinter as tk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        path = self.plan([{"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
                          {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        shown = {}

        def widgets(window):
            for child in window.winfo_children():
                yield child
                yield from widgets(child)

        def operate(root):
            root.update()
            found = list(widgets(root))
            diff = next(w for w in found if w.winfo_class() == "Text")
            shown["diff"] = diff.get("1.0", "end")
            self.assertGreater(diff.winfo_width(), root.winfo_width() // 2)  # the diff gets most of the width
            next(w for w in found if w.winfo_class() == "TCheckbutton" and not w.cget("text")).invoke()  # uncheck 1
            apply_button = next(w for w in found if w.winfo_class() == "TButton" and "選択した変更" in w.cget("text"))
            shown["label"] = apply_button.cget("text")
            with patch("tkinter.messagebox.askyesno", return_value=True):
                apply_button.invoke()
            root.destroy()

        real = tk.Tk.mainloop
        with patch.object(tk.Tk, "mainloop", lambda root, n=0: operate(root)):
            self.assertEqual(write.main(["apply", str(path)]), 0, self.out.getvalue())
        self.assertIs(tk.Tk.mainloop, real)
        self.assertIn("-  const rows = sheet.getRange('A2:F')", shown["diff"])  # the person sees originals
        self.assertIn("（1 件）", shown["label"])
        self.assertEqual(self.original().decode(), CODE)
        self.assertIn(b"return 2;", self.original("lib/Util.gs"))

    def test_a_failure_in_the_window_is_not_recorded_as_declined(self):
        import tkinter as tk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])

        def widgets(window):
            for child in window.winfo_children():
                yield child
                yield from widgets(child)

        def operate(root):
            root.update()
            next(w for w in widgets(root) if w.winfo_class() == "TButton" and "選択した変更" in w.cget("text")).invoke()
            root.destroy()

        with patch.object(tk.Tk, "mainloop", lambda root, n=0: operate(root)), \
                patch.object(gas.Change, "compose", side_effect=RuntimeError("synthetic " + SLACK)):
            self.assertEqual(write.main(["apply", str(path)]), 1)
        self.assertIn("適用前に停止　変更内容を検査できませんでした", self.out.getvalue())
        self.assertEqual(self.history().history()[0][2], "適用前に停止")
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assert_no_leak()

    def test_standalone_scripts(self):
        folder = share.ensure_folder(self.project)
        (folder / "gas" / "Main.gs").write_text("function main() {\n  return 'x';\n}\n", encoding="utf-8")

        def review(project, sid, maximum, pseudonyms, full_books=None, **_):
            return share.prepare(project, sid, "limited", pseudonyms, full_books)
        with patch.object(share, "review", side_effect=review):
            self.assertEqual(read.main(["request", "gas", "--project", self.project.name, "--standalone"]), 0)
        path = self.plan([{"file": "Main.gs", "old": "function main() {", "new": "function start() {"}],
                         gas_label=share.STANDALONE)
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn("function start()", (folder / "gas" / "Main.gs").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
