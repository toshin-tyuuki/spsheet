"""Changes to Apps Script originals proposed against the shared copy. Synthetic sources only."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from spsheet_core import access, projects
from spsheet_get import cell_exports, cli as read, gas as share
from spsheet_write import cli as write, engine, gas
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


def widgets(window):
    for child in window.winfo_children():
        yield child
        yield from widgets(child)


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
        self.shared = share.verify(self.project, BOUND, self.names)
        self.plans = 0

    def place(self, files):
        for name, body in files.items():
            path = self.drop / "gas" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body) if isinstance(body, bytes) else path.write_text(body, encoding="utf-8", newline="\n")

    def original(self, name="Code.gs"):
        return (self.drop / "gas" / name).read_bytes()

    def candidates(self):
        root = share.private_root(self.project) / "candidates"
        return sorted((path for path in root.iterdir() if not path.name.startswith(".stage-")),
                      key=lambda path: path.name) if root.exists() else []

    def share(self, disclosure="limited"):
        def review(project, sid, maximum, pseudonyms, full_books=None, **_):
            return share.prepare(project, sid, disclosure, pseudonyms, full_books)
        with patch.object(share, "review", side_effect=review):
            self.assertEqual(read.main(["request", "gas", "--project", self.project.name, "--id", BOUND]), 0,
                             self.err.getvalue())
        if hasattr(self, "names"):
            self.shared = share.verify(self.project, BOUND, self.names)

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
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        return self.project / "changes" / name

    def apply(self, path, choose=None):
        """Exercise candidate review with a synthetic human selection."""
        seen = {}

        def review(change, on_export, _on_failure=None):
            seen["change"] = change
            numbers = {e.number for e in change.edits} if choose is None else choose(change)
            if numbers:
                try:
                    changed = change.compose(numbers)
                except ReviewError as exc:
                    seen["error"] = str(exc)  # confined to the person's review
                    return
                seen["message"] = on_export(changed, len(numbers))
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

    def test_active_generation_needs_a_confirmed_receipt_for_plan_and_candidate(self):
        path = self.plan([{"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"}])
        store = self.history()
        with store.db:
            self.assertEqual(store.db.execute("UPDATE publication_intents SET state='PENDING'").rowcount, 1)
        with self.assertRaisesRegex(ValueError, "未確定"):
            gas._folder(self.project, self.label)
        code, seen = self.apply(path)
        self.assertNotEqual(code, 0)
        self.assertEqual(seen, {})
        attempt = store.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()[0]
        self.assertEqual((store.attempt_reason(attempt), store.attempt_stage(attempt)),
                         ("gas_history_unconfirmed", "prepare"))
        self.assertEqual(self.candidates(), [])

    def test_saved_plan_cannot_be_silently_rebased_after_republication(self):
        edits = [{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}]
        path = self.plan(edits)
        saved = write.load_plan(path)
        self.assertEqual(gas.with_base(self.project, saved).manifest, saved.manifest)
        self.share()  # same bytes, different release
        with self.assertRaises(ReviewError) as stale:
            gas.with_base(self.project, saved)
        self.assertEqual(stale.exception.reason, "gas_plan_stale")
        self.assertNotEqual(write.load_plan(self.plan(edits)).manifest, saved.manifest)
        self.assertEqual(self.candidates(), [])
        self.assert_no_leak()

    def test_candidate_rechecks_original_and_permission_after_staging(self):
        store = self.history()
        open_private = share.private_open

        def during_stage(path):
            if path.name == "manifest.json":
                if event == "original":
                    self.place({"lib/Util.gs": UTIL.replace("1;", "7;")})
                else:
                    store.update(BOUND, {"gas_edit": ("禁止", 0)})
            return open_private(path)

        for event, new in (("original", "return 2;"), ("policy", "return 3;")):
            with self.subTest(event=event):
                self.place({"lib/Util.gs": UTIL})
                path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": new}])
                with patch.object(share, "private_open", side_effect=during_stage):
                    self.assertEqual(self.apply(path)[0], 1)
                self.assertEqual(store.db.execute(
                    "SELECT state FROM gas_candidate_intents ORDER BY rowid DESC LIMIT 1").fetchone(),
                    ("ABORTED",))
                self.assertEqual(self.candidates(), [])
                self.assertEqual(self.shared_text("lib/Util.gs"), UTIL)
                self.assertEqual(self.original("lib/Util.gs").decode(),
                                 UTIL.replace("1;", "7;") if event == "original" else UTIL)
                self.assert_no_leak()

    def test_an_edit_exports_private_candidate_without_changing_original_or_shared_copy(self):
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
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        result = self.original().decode("utf-8")
        self.assertEqual(result, CODE)
        candidate = self.candidates()[-1]
        candidate_code = (candidate / "Code.gs").read_text(encoding="utf-8")
        self.assertEqual(candidate_code, CODE.replace("A2:F", "A2:G").replace(
            "  return rows.filter",
            "  SpreadsheetApp.getActive().getSheetByName('売上明細').activate();\n  return rows.filter"))
        self.assertEqual((candidate / "lib/New.gs").read_text(encoding="utf-8"), "function added() {\n  return 2;\n}\n")
        self.assertEqual(seen["change"].edits[1].substitutions, [(label, "売上明細")])
        self.assertFalse((self.drop / "backups").exists())
        self.assertEqual(self.shared_text(), text)
        receipt = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["base_manifest_sha256"], seen["change"].plan.manifest)
        self.assertEqual(receipt["candidate_sha256"]["Code.gs"], __import__("hashlib").sha256(
            (candidate / "Code.gs").read_bytes()).hexdigest())
        self.assertEqual(self.history().history()[0][2], "候補出力済み")
        self.assertEqual(self.history().db.execute("SELECT state,effect FROM attempts WHERE action='gas'").fetchall(),
                         [("EXPORTED", "exported")])
        attempt_id = self.history().db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()[0]
        intent = self.history().gas_candidate_intent(attempt_id)
        self.assertEqual(intent[0], candidate.name)
        self.assertEqual(intent[1], gas._candidate_tree_digest(candidate))
        self.assertEqual(intent[2], seen["change"].release_id)
        self.assertEqual(intent[3], "EXPORTED")
        self.assertIn("非公開候補", self.out.getvalue())
        self.assert_no_leak()
        # The same plan cannot create another candidate.
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("受付済み", self.out.getvalue())
        self.assertEqual(len(self.candidates()), 1)

    def test_candidate_preserves_line_endings_and_byte_order_mark(self):
        self.place({"lib/Util.gs": b"\xef\xbb\xbf" + UTIL.replace("\n", "\r\n").encode()})
        self.share()
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 1 + 1;"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs"), b"\xef\xbb\xbf" + UTIL.replace("\n", "\r\n").encode())
        self.assertEqual((self.candidates()[-1] / "lib/Util.gs").read_bytes(),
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
        self.assertEqual(self.history().history()[0][2], "候補出力前に拒否")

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
        self.assertEqual(self.history().history()[0][2], "候補出力前に拒否")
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
                self.assertEqual(code, 1)
                self.assertEqual(self.original().decode(), CODE)
                if "error" in seen:
                    self.assertIn(message, seen["error"])
                    self.assertNotIn(message, self.out.getvalue() + self.err.getvalue())
                else:
                    self.assertIn(message, self.out.getvalue())
        self.assert_no_leak()

    def test_compose_refuses_a_selection_that_does_not_parse(self):
        path = self.plan([
            {"file": "lib/Util.gs", "old": "function util() {", "new": "function util() {\n  if (x) {"},
            {"file": "lib/Util.gs", "old": "  return 1;\n}", "new": "  return 1;\n  }\n}"},
        ])

        code, seen = self.apply(path, lambda _: {1})
        self.assertEqual(code, 1)
        self.assertIn("解析できません", seen["error"])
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

        with patch.object(gas, "review", side_effect=lambda change, on_export, _on_failure=None:
                          on_export(change.compose(revoke(change)), 1)):
            self.assertEqual(write.main(["retry", str(path)]), 1)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertEqual(store.rules(BOUND).get("gas_edit"), ("禁止", 0))
        retry_digest = store.db.execute("SELECT digest FROM retry_attempts WHERE proposal_digest=? "
                                        "ORDER BY created DESC LIMIT 1",
                                        (engine.fingerprint(write.load_plan(path)),)).fetchone()[0]
        self.assertEqual(store.db.execute("SELECT status FROM jobs WHERE digest=?", (retry_digest,)).fetchall(),
                         [("候補出力前に拒否",)])

        other = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 5;"}])
        other_digest = engine.fingerprint(write.load_plan(other))
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(write.main(["apply", str(other)]), 1)
        self.assertEqual(store.db.execute("SELECT status FROM jobs WHERE digest=?", (other_digest,)).fetchall(),
                         [("禁止",)], self.out.getvalue() + self.err.getvalue())
        with self.assertRaises(ValueError):
            store.update(BOUND, {"gas_edit": ("許可", 0)})

    def test_candidate_publish_failure_leaves_sources_unchanged(self):
        shared_before = self.shared_text()
        path = self.plan([{"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
                          {"file": "extra/New.gs", "new": "function added() {}\n"},
                          {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        with patch.object(gas.os, "rename", side_effect=OSError("synthetic")):
            code, seen = self.apply(path)
        self.assertEqual(code, 1)
        self.assertEqual(self.original().decode(), CODE)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertFalse((self.drop / "gas" / "extra").exists())
        self.assertEqual(self.shared_text(), shared_before)
        self.assertEqual(self.history().db.execute("SELECT state FROM attempts WHERE action='gas'").fetchall(),
                         [("REJECTED_NOT_APPLIED",)],
                         (self.out.getvalue() + self.err.getvalue()
                          + repr(self.history().db.execute("SELECT * FROM gas_candidate_intents").fetchall())
                          + repr(self.history().db.execute("SELECT digest,status FROM jobs").fetchall())))
        self.assertEqual(self.candidates(), [])
        self.assert_no_leak()

    def test_candidate_export_failure_is_not_retried_by_the_ai(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        with patch.object(gas.Change, "export_candidate", side_effect=RuntimeError("synthetic")):
            self.assertEqual(self.apply(path)[0], 1)
        self.assertEqual(self.history().history()[0][2], "候補出力前に停止")
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("受付済み", self.out.getvalue())
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(write.main(["retry", str(path)]), 1)

    def test_candidate_with_unconfirmed_history_is_not_recreated(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        original_export = gas.Change.export_candidate

        def inspect_intent_before_output(change, changed, candidate_id, expected_digest=None, *, on_placed=None):
            store = self.history()
            intent = store.gas_candidate_intent(store.db.execute(
                "SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()[0])
            self.assertEqual(intent, (candidate_id, expected_digest, change.release_id, "INTENT"))
            self.assertEqual(store.db.execute("SELECT state FROM attempts WHERE action='gas'").fetchone()[0],
                             "DISPATCHING")
            self.assertEqual(self.candidates(), [])
            return original_export(change, changed, candidate_id, expected_digest, on_placed=on_placed)

        with (patch.object(gas.Change, "export_candidate", new=inspect_intent_before_output),
              patch.object(access.Store, "finish_gas_candidate_intent", side_effect=OSError("synthetic"))):
            self.assertEqual(self.apply(path)[0], 3)
        candidate = self.candidates()[-1]
        self.assertIn(b"return 2;", (candidate / "lib/Util.gs").read_bytes())
        self.assertEqual(self.history().db.execute("SELECT state,effect FROM attempts WHERE action='gas'").fetchall(),
                         [("HISTORY_PENDING", "exported")])
        intent = self.history().db.execute("SELECT state,candidate_id,candidate_digest FROM gas_candidate_intents").fetchone()
        self.assertEqual(intent, ("INTENT", candidate.name, gas._candidate_tree_digest(candidate)))
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(self.apply(path)[0], 1)
        self.assertEqual(len(self.candidates()), 1)

    def test_unshared_unparseable_source_does_not_block_shared_edit(self):
        self.place({"Unshared.gs": "function unfinished("})
        self.share()
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        code, _ = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(len(self.candidates()), 1)

    def test_post_placement_read_failure_keeps_candidate_effect_after_restart(self):
        import sqlite3
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        with patch.object(gas, "_candidate_tree_digest", side_effect=OSError("synthetic read fault")), \
                patch.object(access.Store, "gas_candidate_intent",
                             side_effect=sqlite3.OperationalError("synthetic ledger read fault")):
            code, seen = self.apply(path)
        self.assertEqual(code, 3)
        self.assertIn("配置されました", seen["message"])
        self.assert_one_candidate_after_restart(path)

    def test_rename_error_after_placement_is_not_reported_as_rejection(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        rename = os.rename

        def place_then_fail(source, target):
            rename(source, target)
            raise OSError("synthetic post-placement error")

        with patch.object(gas.os, "rename", side_effect=place_then_fail):
            code, seen = self.apply(path)
        self.assertEqual(code, 3)
        self.assertIn("配置されました", seen["message"])
        self.assert_one_candidate_after_restart(path)

    def assert_one_candidate_after_restart(self, path):
        self.assertEqual(len(self.candidates()), 1)
        self.assertEqual(self.history().db.execute(
            "SELECT state,effect FROM attempts WHERE action='gas'").fetchone(), ("HISTORY_PENDING", "exported"))
        state = self.history()
        attempt, = state.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()
        self.assertEqual(state.gas_candidate_intent(attempt)[3], "INTENT")
        state.db.close()
        restarted = engine.Store(self.home / "history.sqlite")
        self.addCleanup(restarted.db.close)
        self.assertEqual(gas.process(restarted, write.load_plan(path), self.project.name, retry=True).status,
                         "duplicate")
        self.assertEqual(len(self.candidates()), 1)

    def test_rename_error_with_unverifiable_placement_remains_unknown(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        rename = os.rename

        def place_then_fail(source, target):
            rename(source, target)
            raise OSError("synthetic post-placement error")

        with patch.object(gas.os, "rename", side_effect=place_then_fail), \
                patch.object(gas, "_candidate_tree_digest", side_effect=OSError("synthetic read fault")):
            code, seen = self.apply(path)
        self.assertEqual(code, 3)
        self.assertEqual(len(self.candidates()), 1)
        self.assertIn("照合できません", seen["message"])
        state = self.history()
        self.assertEqual(state.db.execute(
            "SELECT state,effect FROM attempts WHERE action='gas'").fetchone(), ("UNKNOWN", "unknown"))
        attempt, = state.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()
        self.assertEqual(state.gas_candidate_intent(attempt)[3], "INTENT")
        state.db.close()

    @unittest.skipIf(os.name == "nt", "POSIX mode checks require Linux")
    def test_private_candidate_modes_hold_under_umask_022_and_077(self):
        for mask in (0o022, 0o077):
            with self.subTest(umask=oct(mask)):
                path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": f"return {mask};"}])
                previous = os.umask(mask)
                try:
                    self.assertEqual(self.apply(path)[0], 0, self.out.getvalue() + self.err.getvalue())
                finally:
                    os.umask(previous)
                candidate = self.candidates()[-1]
                for folder in (candidate, candidate / "lib"):
                    self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
                for file in (candidate / "lib" / "Util.gs", candidate / "manifest.json"):
                    self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)

    def test_receiver_exports_the_same_private_candidate(self):
        from spsheet_auto import server
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        proposal = write.load_plan(path)
        with patch.object(gas, "review", side_effect=lambda change, on_export, _on_failure=None: on_export(change.compose({1}), 1)):
            code, message = server.dispatch({"write": asdict(proposal), "review": True, "project": self.project.name})
        self.assertEqual(code, 0, message)
        self.assertIn("候補", message)
        self.assertIn(b"return 1;", self.original("lib/Util.gs"))
        self.assertIn(b"return 2;", (self.candidates()[-1] / "lib/Util.gs").read_bytes())
        for value in CANARIES:
            self.assertNotIn(value, message)

    def label_of(self, constant):
        line = next(line for line in self.shared_text().splitlines() if f"const {constant} " in line)
        return line.split("'")[1]

    def assert_hidden_edits_refused(self, edits):
        for edit in edits:
            with self.subTest(edit=edit["new"][:40]):
                code, seen = self.apply(self.plan([edit]))
                self.assertEqual(code, 1)
                self.assertIn("AIに見える", seen["error"])
                self.assertNotIn(seen["error"], self.out.getvalue() + self.err.getvalue())
                self.assertEqual(self.candidates(), [])
                self.assertEqual(self.original().decode(), CODE)

    def test_candidate_selection_never_makes_hidden_values_visible(self):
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
        self.assert_hidden_edits_refused(cases)
        # Kept inside a string where the redaction hides it again, the same label is fine.
        path = self.plan([{"file": "Code.gs", "old": "  return rows.filter",
                           "new": f"  Logger.log('{team}');\n  return rows.filter"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertNotIn("Logger.log('tokyoSales')", self.original().decode())
        self.assertNotIn("Logger.log('tokyoSales')", self.shared_text())
        self.assertIn("Logger.log('tokyoSales')", (self.candidates()[-1] / "Code.gs").read_text(encoding="utf-8"))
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
        self.assert_hidden_edits_refused(cases)

    def test_values_that_cannot_be_restored_are_shown_to_the_person_not_answered_to_the_ai(self):
        team = self.label_of("TEAM")
        path = self.plan([
            {"file": "lib/Util.gs", "old": "return 1;", "new": "return '〈秘密〉';"},
            {"file": "lib/Util.gs", "old": "function util() {", "new": f"function util() {{\n  Logger.log('{team}');"},
        ])
        seen = {}

        def review(change, on_export, _on_failure=None):
            seen["problems"] = [edit.problem for edit in change.edits]
            try:
                change.compose({1})
            except ReviewError:
                seen["refused"] = True
            seen["message"] = on_export(change.compose({2}), 1)
        with patch.object(gas, "review", side_effect=review):
            self.assertEqual(write.main(["apply", str(path)]), 0, self.out.getvalue())
        self.assertTrue(seen["refused"])
        self.assertIsNotNone(seen["problems"][0])
        self.assertIsNone(seen["problems"][1])
        self.assertIn("Logger.log('tokyoSales')", (self.candidates()[-1] / "lib/Util.gs").read_text(encoding="utf-8"))
        self.assertNotIn("秘密", self.out.getvalue())

    def test_deleting_a_hidden_credential_is_pointed_out(self):
        path = self.plan([{"file": "Code.gs", "old": "const SLACK_TOKEN = '〈秘密〉';\n", "new": ""}])
        code, seen = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue())
        edit = seen["change"].edits[0]
        self.assertEqual((edit.hidden_removed, edit.secrets_removed), (1, 1))
        self.assertIn(SLACK, self.original().decode())
        self.assertNotIn(SLACK, (self.candidates()[-1] / "Code.gs").read_text(encoding="utf-8"))

    def test_edits_meeting_at_one_point_keep_their_order(self):
        path = self.plan([{"file": "lib/Util.gs", "old": "1;", "new": "1; a();"},
                          {"file": "lib/Util.gs", "old": "\n}", "new": " b();\n}"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn(b"return 1; a(); b();\n}", (self.candidates()[-1] / "lib/Util.gs").read_bytes())

    def test_candidate_export_does_not_publish_or_rewrite_shared_sources(self):
        before = self.shared_text("lib/Util.gs")
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        with patch.object(share, "prepare", side_effect=AssertionError):
            self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual(self.shared_text("lib/Util.gs"), before)
        self.assertEqual(self.original("lib/Util.gs"), UTIL.encode())
        self.assertIn(b"return 2;", (self.candidates()[-1] / "lib/Util.gs").read_bytes())
        self.assert_no_leak()

    def test_candidate_is_private_and_does_not_depend_on_share_permission(self):
        store = self.history()
        store.update(BOUND, {"gas": ("禁止", 0)})
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertTrue(self.candidates())
        self.assertEqual(self.shared_text("lib/Util.gs"), "function util() {\n  return 1;\n}\n")

    def test_window_applies_only_the_checked_edits(self):
        import tkinter as tk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        path = self.plan([{"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
                          {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])
        shown = {}

        def operate(root):
            root.update()
            if os.name == "nt":
                from tk_screenshot import capture_tk_window
                root.title("spsheet-test-gas-review")
                capture_tk_window(root, "gas-review.png")
            found = list(widgets(root))
            diff = next(w for w in found if w.winfo_class() == "Text")
            shown["diff"] = diff.get("1.0", "end")
            self.assertGreater(diff.winfo_width(), root.winfo_width() // 2)  # the diff gets most of the width
            next(w for w in found if w.winfo_class() == "TCheckbutton" and not w.cget("text")).invoke()  # uncheck 1
            apply_button = next(w for w in found if w.winfo_class() == "TButton" and "選択した変更" in w.cget("text"))
            shown["label"] = apply_button.cget("text")
            with patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
                next(w for w in found if w.winfo_class() == "TButton" and "見送" in w.cget("text")).invoke()
                self.assertEqual(confirm.call_args.kwargs["default"], "no")
            apply_button.invoke()
            dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
            next(w for w in widgets(dialog) if w.winfo_class() == "TButton" and "戻る" in w.cget("text")).invoke()
            self.assertEqual(self.candidates(), [])
            self.assertEqual(apply_button.cget("text"), shown["label"])
            apply_button.invoke()
            dialog = next(w for w in root.winfo_children() if isinstance(w, tk.Toplevel))
            if os.name == "nt":
                dialog.title("spsheet-test-gas-final-diff")
                capture_tk_window(dialog, "gas-final-diff.png")
            next(w for w in widgets(dialog) if w.winfo_class() == "TButton" and "候補に出力" in w.cget("text")).invoke()
            root.update_idletasks()
            self.assertFalse(apply_button.winfo_exists())
            shown["result"] = "".join(w.cget("text") for w in widgets(root) if w.winfo_class() == "TLabel")
            root.destroy()

        real = tk.Tk.mainloop
        with patch.object(tk.Tk, "mainloop", lambda root, n=0: operate(root)):
            self.assertEqual(write.main(["apply", str(path)]), 0, self.out.getvalue())
        self.assertIs(tk.Tk.mainloop, real)
        self.assertIn("const rows = sheet.getRange('A2:F')", shown["diff"])
        self.assertIn("（1 件）", shown["label"])
        self.assertEqual(self.original().decode(), CODE)
        self.assertEqual(self.original("lib/Util.gs"), UTIL.encode())
        candidate = self.candidates()[-1]
        self.assertIn(candidate.name, shown["result"])
        self.assertNotIn(candidate.name, self.out.getvalue() + self.err.getvalue())
        self.assertFalse((candidate / "Code.gs").exists())
        self.assertIn(b"return 2;", (candidate / "lib/Util.gs").read_bytes())

    def test_a_failure_in_the_window_is_not_recorded_as_declined(self):
        import tkinter as tk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])

        def operate(root):
            root.update()
            next(w for w in widgets(root) if w.winfo_class() == "TButton" and "選択した変更" in w.cget("text")).invoke()
            root.destroy()

        with patch.object(tk.Tk, "mainloop", lambda root, n=0: operate(root)), \
                patch.object(gas.Change, "compose", side_effect=RuntimeError("synthetic " + SLACK)):
            self.assertEqual(write.main(["apply", str(path)]), 1)
        self.assertIn("候補出力前に停止しました", self.out.getvalue())
        self.assertEqual(self.history().history()[0][2], "候補出力前に停止")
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
        self.assertIn("function main()", (folder / "gas" / "Main.gs").read_text(encoding="utf-8"))
        self.assertIn("function start()", (self.candidates()[-1] / "Main.gs").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
