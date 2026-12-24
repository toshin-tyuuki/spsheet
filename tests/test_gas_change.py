"""Changes to Apps Script originals proposed against the shared copy. Synthetic sources only."""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject, text_request
from spsheet_core import access, outcome
from spsheet_get import cell_exports, gas_records, gas_redact
from spsheet_get import cli as read
from spsheet_get import gas as share
from spsheet_write import cli as write
from spsheet_write import engine, gas
from spsheet_write.changes import ReviewError
from tk_support import run_with_driver, tk_root, widgets

BOUND = "1BoundSheetIdAbCdEfGhIjKlMnOpQrStUvWxYz012"
MASTER = "1MasterSheetId9876543210ZyXwVuTsRqPoNmLkJi"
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


class GasChangeTest(OfflineProject):
    project_name = "合成案件"

    def setUp(self):
        super().setUp()
        self.drop = share.ensure_folder(self.project, BOUND, "合成ブック")
        self.place({"Code.gs": CODE, "lib/Util.gs": UTIL, "index.html": HTML})
        self.share()
        self.label = self.names.spreadsheet(BOUND)[1:-1]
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
        return (
            sorted((path for path in root.iterdir() if not path.name.startswith(".stage-")), key=lambda path: path.name)
            if root.exists()
            else []
        )

    def share(self, disclosure="limited", selected=None, reveal_books=()):
        def review(project, sid, pseudonyms, full_books=None, **_):
            if reveal_books:
                full_books.books.update(reveal_books)  # checked in the preview for this share
            bundle = share.prepare(project, sid, disclosure, pseudonyms, full_books)
            if selected is not None:
                bundle.results = [
                    result
                    if result.name in selected
                    else gas_redact.Result(result.name, None, "人が共有対象から外しました")
                    for result in bundle.results
                ]
            return bundle

        with patch.object(share, "review", side_effect=review):
            self.assertEqual(
                read.main(["request", "gas", "--project", self.project.name, "--id", BOUND]), 0, self.err.getvalue()
            )
        self.names = cell_exports.project_pseudonyms(self.project)
        self.shared = share.verify(self.project, BOUND, self.names)

    def test_partial_share_allows_an_edit_only_to_an_included_file(self):
        self.share(selected={"Code.gs"})
        path = self.plan([{"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"}])
        code, _ = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        candidate = self.candidates()[-1]
        self.assertEqual(
            sorted(p.relative_to(candidate).as_posix() for p in candidate.rglob("*") if p.is_file()),
            ["Code.gs", "manifest.json"],
        )
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertNotIn("function util", (self.shared / "Code.gs").read_text(encoding="utf-8"))

    def test_only_the_person_learns_that_a_new_file_has_an_unshared_name(self):
        self.share(selected={"Code.gs"})
        answers = []
        for name in ("lib/util.gs", "lib/Unrelated.gs"):  # the first differs from an unshared file in letter case
            path = self.plan([{"file": name, "new": "function x() {}\n"}])
            before = len(self.out.getvalue())
            code, seen = self.apply(path, lambda change: set())
            answers.append((code, "共有していない" in self.out.getvalue()[before:] + self.err.getvalue()))
            self.assertEqual(seen["change"].edits[0].problem is not None, name == "lib/util.gs")
        self.assertEqual(answers, [(1, False)] * 2)

    def test_partial_share_rejects_an_edit_to_an_omitted_file_without_leaking_it(self):
        secret = "OMITTED-CODE-CANARY-93C8A1"
        self.place({"lib/Util.gs": f"function util() {{ return '{secret}'; }}\n"})
        self.share(selected={"Code.gs"})
        draft = self.project / "changes" / "omitted-edit.json"
        draft.write_text(
            json.dumps(
                {
                    "gas": self.label,
                    "purpose": "合成の変更",
                    "edits": [{"file": "lib/Util.gs", "old": f"'{secret}'", "new": "'changed'"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with self.assertRaises(SystemExit) as rejected:
            write.main(["plan", "--project", self.project.name, "--changes", draft.name, "-o", "omitted.plan.json"])
        self.assertEqual(rejected.exception.code, 2)
        self.assertEqual(self.candidates(), [])
        self.assertNotIn(secret, self.out.getvalue() + self.err.getvalue())

    def test_fully_vetoed_proposal_is_refused_without_opening_a_review(self):
        path = self.util_plan()
        plan = write.load_plan(path)
        store = self.history(engine.Store)
        store.reject_gas_edits(BOUND, plan.edits, [1])
        opened = []
        with patch.object(gas, "review", side_effect=lambda *args: opened.append(args)):
            code = write.main(["apply", str(path)])
        self.assertNotEqual(code, 0)
        self.assertEqual(opened, [])
        self.assertIn("却下済みの変更は再依頼できません", self.out.getvalue())
        self.assertEqual(self.candidates(), [])
        with patch.object(gas, "review", side_effect=lambda *args: opened.append(args)):
            self.assertNotEqual(write.main(["retry", str(path)]), 0)  # Still rejected.
            self.assertEqual(opened, [])
            [(digest, _)] = store.list_vetoes(BOUND)
            self.assertTrue(store.restore_veto(BOUND, digest))
            write.main(["retry", str(path)])
        self.assertEqual(len(opened), 1)  # Released: the human review opens again.
        self.assertEqual(self.candidates(), [])

    def test_gas_plan_save_enforces_size_limit(self):
        from spsheet_write import changes

        oversized = gas.GasPlan(
            self.label, "巨大テスト", [{"file": "lib/Util.gs", "old": "return 1;", "new": "x" * (changes.LIMIT + 1)}]
        )
        target = self.project / "changes" / "too-big.plan.json"
        with self.assertRaises(changes.ReviewError):
            oversized.save(target)
        self.assertFalse(target.exists())

    def test_rejecting_and_closing_gas_review_records_vetoed_status(self):
        path = self.util_plan()

        def reject_then_close(change, _on_export, _on_failure):
            change.on_reject([1])

        with patch.object(gas, "review", side_effect=reject_then_close):
            code = write.main(["apply", str(path)])
        self.assertNotEqual(code, 0)
        store = self.history(engine.Store)
        digest = engine.fingerprint(write.load_plan(path))
        row = store.db.execute("SELECT status FROM jobs WHERE digest=?", (digest,)).fetchone()
        self.assertEqual(row[0], "却下")
        self.assertEqual(len(store.list_vetoes(BOUND)), 1)

    def test_partial_gas_rejection_then_close_is_mixed(self):
        path = self.plan(
            [
                {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"},
                {"file": "lib/Extra.gs", "new": "function extra() { return 0; }\n"},
            ]
        )

        def reject_first_then_close(change, _on_export, _on_failure):
            change.on_reject([1])

        store = self.history(engine.Store)
        plan = write.load_plan(path)
        with patch.object(gas, "review", side_effect=reject_first_then_close):
            outcome_obj = gas.process(store, plan, self.project.name)
        payload = outcome_obj.project("write", "R-" + "2" * 32)
        self.assertEqual((payload["status"], payload["denied_ops"], payload["reason"]), ("mixed", [1], "vetoed"))
        digest = engine.fingerprint(plan)
        row = store.db.execute("SELECT status FROM jobs WHERE digest=?", (digest,)).fetchone()
        self.assertEqual(row[0], "一部却下")

    def shared_text(self, name="Code.gs"):
        return (self.shared / name).read_text(encoding="utf-8")

    def plan(self, edits, gas_label=None):
        """What the AI does: a draft in changes/ and spsheet-write plan."""
        self.plans += 1
        draft = self.project / "changes" / f"draft{self.plans}.json"
        draft.write_text(
            json.dumps({"gas": gas_label or self.label, "purpose": "合成の変更", "edits": edits}, ensure_ascii=False),
            encoding="utf-8",
        )
        name = f"change{self.plans}.plan.json"
        code = write.main(["plan", "--project", self.project.name, "--changes", draft.name, "-o", name])
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        return self.project / "changes" / name

    def util_plan(self):
        return self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}])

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
        with self.assertRaisesRegex(ValueError, "確定していません"):
            gas._folder(self.project, self.label)
        code, seen = self.apply(path)
        self.assertNotEqual(code, 0)
        self.assertEqual(seen, {})
        attempt = store.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()[0]
        self.assertEqual(
            (store.attempt_reason(attempt), store.attempt_stage(attempt)), ("gas_history_unconfirmed", "prepare")
        )
        self.assertEqual(self.candidates(), [])

    def test_missing_original_record_asks_for_a_new_share(self):
        plan = write.load_plan(self.util_plan())
        with (
            patch.object(gas_records, "gas_originals_and_books", return_value=(None, None)),
            self.assertRaises(ReviewError) as missing,
        ):
            gas.Change(self.history(engine.Store), self.project, plan, self.names)
        self.assertEqual(missing.exception.reason, "gas_redaction_changed")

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

    def source_rows(self):
        with cell_exports._registry() as db:
            return db.execute("SELECT * FROM gas_sources WHERE book=?", (BOUND,)).fetchall()

    def test_another_spelling_of_the_registered_folder_is_the_same_source(self):
        # An older migration stored the drop folder in a spelling the lookup never produces.
        [(project, book, path, source_id)] = self.source_rows()
        with cell_exports._registry() as db, db:
            db.execute("UPDATE gas_sources SET path=?", (str(self.drop / "gas" / ".."),))
        before = self.source_rows()
        self.assertNotEqual(before[0][2], path)
        code, _ = self.apply(self.util_plan())
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(len(self.candidates()), 1)
        self.assertEqual(self.source_rows(), before)  # A candidate reads the registration, never writes it.
        self.share()
        self.assertEqual(self.source_rows(), [(project, book, path, source_id)])

    def test_second_folder_for_the_same_book_stops_with_a_recovery_reason(self):
        path = self.util_plan()
        rows, shared = self.source_rows(), self.shared
        copy = shutil.copytree(self.drop, self.drop.with_name("0-copy"))
        self.assertEqual(share.find(share.private_root(self.project), BOUND), copy)
        payload = gas.process(self.history(engine.Store), write.load_plan(path), self.project.name).project(
            "write", "R-" + "5" * 32
        )
        self.assertEqual(
            [payload[k] for k in ("status", "reason", "stage", "history", "safe_next")],
            ["invalid", "gas_source_mismatch", "admission", "not_asserted", "ask_human_review"],
        )
        with self.assertRaises(AssertionError):
            self.share()
        self.assertIn(outcome.REASONS["gas_source_mismatch"], self.out.getvalue() + self.err.getvalue())
        self.assertEqual(self.source_rows(), rows)
        self.assertEqual(share.verify(self.project, BOUND, self.names), shared)
        # Recovery: take the unused copy out of the drop area; nothing was registered over or lost.
        copy.rename(self.folder / "kept-copy")
        code, _ = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        self.share()
        self.assertEqual(self.source_rows(), rows)

    def test_unregistered_standalone_proposal_creates_no_folder_or_source_row(self):
        label = share.standalone_label("未登録ミント")
        plan = gas.GasPlan(
            label, "合成の目的", [{"file": "New.gs", "new": "function added() { return 1; }\n"}], manifest="0" * 64
        )
        store = self.history(engine.Store)
        root = share.private_root(self.project)
        self.assertFalse((root / label).exists())
        with self.assertRaises(ReviewError) as raised:
            gas.Change(store, self.project, plan, self.names)
        self.assertEqual(raised.exception.reason, "gas_source_changed")
        outcome_obj = gas.process(store, plan, self.project.name)
        payload = outcome_obj.project("write", "R-" + "3" * 32)
        self.assertEqual((payload["status"], payload["reason"]), ("invalid", "gas_release_mismatch"))
        self.assertFalse((root / label).exists())
        with cell_exports._registry() as db:
            rows = db.execute("SELECT COUNT(*) FROM gas_sources WHERE book=?", (label,)).fetchone()
        self.assertEqual(rows[0], 0)
        self.assertEqual(self.candidates(), [])

    def test_proposal_for_project_without_pseudonyms_creates_no_registration(self):
        bare = self.project.parent / "bare-project"
        bare.mkdir()
        label = share.standalone_label("未登録ミント")
        plan = gas.GasPlan(
            label, "合成の目的", [{"file": "New.gs", "new": "function added() { return 1; }\n"}], manifest="0" * 64
        )
        store = self.history(engine.Store)
        with tempfile.TemporaryDirectory() as temporary:
            missing_home = Path(temporary) / "no-home"
            with patch.object(access, "home", return_value=missing_home):
                outcome_obj = gas.process(store, plan, "bare-project")
            self.assertFalse(missing_home.exists())
        payload = outcome_obj.project("write", "R-" + "4" * 32)
        self.assertEqual((payload["status"], payload["reason"]), ("invalid", "gas_release_mismatch"))
        self.assertEqual(list(bare.iterdir()), [])
        self.assertEqual(self.candidates(), [])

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
                self.assertEqual(
                    store.db.execute("SELECT state FROM gas_candidate_intents ORDER BY rowid DESC LIMIT 1").fetchone(),
                    ("ABORTED",),
                )
                self.assertEqual(self.candidates(), [])
                self.assertEqual(self.shared_text("lib/Util.gs"), UTIL)
                self.assertEqual(
                    self.original("lib/Util.gs").decode(), UTIL.replace("1;", "7;") if event == "original" else UTIL
                )
                self.assert_no_leak()

    def test_candidate_artifact_is_generated_once_for_intent_and_placement(self):
        path = self.util_plan()
        generate = gas.Change.candidate_artifact
        calls = []

        def counting(owner, changed, candidate_id):
            calls.append(candidate_id)
            return generate(owner, changed, candidate_id)

        with patch.object(gas.Change, "candidate_artifact", counting):
            code, _seen = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.candidates()), 1)

    def test_an_edit_exports_private_candidate_without_changing_original_or_shared_copy(self):
        text = self.shared_text()
        label = self.label_of("SHEET")
        path = self.plan(
            [
                {"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
                {
                    "file": "Code.gs",
                    "old": "  return rows.filter",
                    "new": f"  SpreadsheetApp.getActive().getSheetByName('{label}').activate();\n  return rows.filter",
                },
                {"file": "lib/New.gs", "new": "function added() {\n  return 2;\n}\n"},
            ]
        )
        self.assertNotIn(SLACK, path.read_text(encoding="utf-8"))
        code, seen = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        result = self.original().decode("utf-8")
        self.assertEqual(result, CODE)
        candidate = self.candidates()[-1]
        candidate_code = (candidate / "Code.gs").read_text(encoding="utf-8")
        self.assertEqual(
            candidate_code,
            CODE.replace("A2:F", "A2:G").replace(
                "  return rows.filter",
                "  SpreadsheetApp.getActive().getSheetByName('売上明細').activate();\n  return rows.filter",
            ),
        )
        self.assertEqual((candidate / "lib/New.gs").read_text(encoding="utf-8"), "function added() {\n  return 2;\n}\n")
        self.assertEqual(seen["change"].edits[1].substitutions, [(label, "売上明細")])
        self.assertFalse((self.drop / "backups").exists())
        self.assertEqual(self.shared_text(), text)
        receipt = json.loads((candidate / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["base_manifest_sha256"], seen["change"].plan.manifest)
        self.assertEqual(
            receipt["candidate_sha256"]["Code.gs"],
            __import__("hashlib").sha256((candidate / "Code.gs").read_bytes()).hexdigest(),
        )
        self.assertEqual(self.history().history()[0][2], "候補出力済み")
        self.assertEqual(
            self.history().db.execute("SELECT state,effect FROM attempts WHERE action='gas'").fetchall(),
            [("EXPORTED", "exported")],
        )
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

    @unittest.skipUnless(os.name == "nt", "Windows ACL test")
    def test_candidate_allows_read_only_ancestors_and_keeps_files_private(self):
        def grant(path, rights):
            subprocess.run(
                ["icacls.exe", str(path), "/grant:r", f"*S-1-1-0:{rights}"], check=True, capture_output=True, timeout=10
            )

        grant(self.home, "(OI)(CI)(RX)")
        self.assertFalse(share.verify_release_acl((self.home, self.home / "sources")))
        self.assertEqual(self.apply(self.util_plan())[0], 0, self.out.getvalue() + self.err.getvalue())
        (candidate,) = self.candidates()
        sample = candidate / "lib" / "Util.gs"
        self.assertTrue(share.verify_release_acl((candidate, sample)))
        grant(sample, "(RX)")
        self.assertFalse(share.verify_release_acl((sample,), read_only_parents=(sample,)))

        grant(self.home, "(OI)(CI)(M)")
        plan = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 3;"}])
        self.assertEqual(self.apply(plan)[0], 1)
        self.assertIn("非公開候補のアクセス制限を確認できません", self.out.getvalue())
        self.assertEqual(self.candidates(), [candidate])

    def test_candidate_gets_no_gas_reader_exception(self):
        self.assertEqual(self.apply(self.util_plan())[0], 0, self.out.getvalue() + self.err.getvalue())
        (candidate,) = self.candidates()
        sample = candidate / "lib" / "Util.gs"
        if os.name == "nt":
            reader_name = "*S-1-5-11"
        else:
            import grp

            reader_name = grp.getgrgid(os.getegid()).gr_name
        with patch.dict(os.environ, {"SPSHEET_GAS_READER": reader_name}):
            self.assertTrue(share.verify_release_acl((candidate, sample)))
            share._grant_gas_reader((candidate, sample), share._gas_reader())
            # The reader exception applies to shared releases only, never to candidates.
            self.assertFalse(share.verify_release_acl((candidate, sample)))

    def test_candidate_preserves_line_endings_and_byte_order_mark(self):
        self.place({"lib/Util.gs": b"\xef\xbb\xbf" + UTIL.replace("\n", "\r\n").encode()})
        self.share()
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 1 + 1;"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs"), b"\xef\xbb\xbf" + UTIL.replace("\n", "\r\n").encode())
        self.assertEqual(
            (self.candidates()[-1] / "lib/Util.gs").read_bytes(),
            b"\xef\xbb\xbf" + UTIL.replace("1;", "1 + 1;").replace("\n", "\r\n").encode(),
        )

    def test_stale_and_changed_originals_are_refused(self):
        path = self.util_plan()
        self.place({"lib/Util.gs": UTIL.replace("1", "5")})
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("原本が変更", self.out.getvalue())
        self.assertIn(b"return 5;", self.original("lib/Util.gs"))
        # A later stored-setting change does not alter the recorded share: the candidate
        # still reproduces the detailed copy the AI saw, from the share-time record.
        self.place({"lib/Util.gs": UTIL})
        store = self.history()
        self.share("full")
        self.assertIn("売上明細", self.shared_text())
        path = self.util_plan()
        store.update(BOUND, {}, auto_disclosure="full")
        store.update(BOUND, {}, auto_disclosure="limited")
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual((self.candidates()[-1] / "lib/Util.gs").read_bytes(), UTIL.replace("1;", "2;").encode())
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_candidate_reproduction_uses_the_books_revealed_at_share_time(self):
        # The referenced book was checked in the preview for this share: its ID and tab
        # name are shared, and that exact set is recorded outside the shared tree.
        store = self.history()
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )
        self.share("full", reveal_books={MASTER})
        self.assertIn(MASTER, self.shared_text())
        self.assertIn("顧客台帳", self.shared_text())
        manifest = json.loads((self.shared / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("revealed_books", manifest)
        self.assertEqual(manifest["revealed_books_format"], share.REVEALED_BOOKS_FORMAT)
        self.assertEqual(gas_records.gas_disclosed_books(self.shared), sorted([BOUND, MASTER]))
        # A later stored-setting change to either book cannot narrow the recorded share.
        store.update(BOUND, {}, auto_disclosure="full")
        store.update(MASTER, {}, auto_disclosure="full")
        store.update(BOUND, {}, auto_disclosure="limited")
        store.update(MASTER, {}, auto_disclosure="limited")
        self.assertEqual(self.apply(self.util_plan())[0], 0, self.out.getvalue())
        self.assertEqual((self.candidates()[-1] / "lib/Util.gs").read_bytes(), UTIL.replace("1;", "2;").encode())
        path = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 3;"}])
        before = set(self.candidates())
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual(
            ((set(self.candidates()) - before).pop() / "lib/Util.gs").read_bytes(), UTIL.replace("1;", "3;").encode()
        )
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_a_book_revealed_in_a_later_included_file_reproduces_after_the_first_is_excluded(self):
        # Code.gs (processed first) and Report.gs both show MASTER in detail, but only
        # Report.gs is shared. The recorded set must still contain MASTER from the
        # included file: the candidate reproduces the share, and a setting change to
        # MASTER during review then stops the next candidate.
        store = self.history()
        code = "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n" % MASTER
        self.place({"Code.gs": code, "Report.gs": code})
        self.share("full", selected={"Report.gs", "lib/Util.gs"}, reveal_books={MASTER})
        self.assertEqual(gas_records.gas_disclosed_books(self.shared), sorted([BOUND, MASTER]))
        self.assertIn(MASTER, self.shared_text("Report.gs"))
        self.assertIn("顧客台帳", self.shared_text("Report.gs"))
        self.assertEqual(self.apply(self.util_plan())[0], 0, self.out.getvalue())
        self.assertEqual((self.candidates()[-1] / "lib/Util.gs").read_bytes(), UTIL.replace("1;", "2;").encode())

        path = self.util_plan()

        def change_reference(change):
            store.update(MASTER, {}, auto_disclosure="full")
            store.update(MASTER, {}, auto_disclosure="limited")
            return {e.number for e in change.edits}

        before = set(self.candidates())
        applied, _seen = self.apply(path, choose=change_reference)
        self.assertEqual(applied, 1)
        self.assertEqual(set(self.candidates()), before)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_a_later_setting_does_not_widen_a_masked_share(self):
        # Shared masked: a later setting cannot add the reference to the reproduction.
        store = self.history()
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )
        self.share("limited")
        self.assertNotIn(MASTER, self.shared_text())
        self.assertNotIn("顧客台帳", self.shared_text())
        store.update(MASTER, {}, auto_disclosure="full")
        store.update(BOUND, {}, auto_disclosure="full")
        self.assertEqual(self.apply(self.util_plan())[0], 0, self.out.getvalue())
        self.assertEqual((self.candidates()[-1] / "lib/Util.gs").read_bytes(), UTIL.replace("1;", "2;").encode())

    def test_a_reference_changed_during_review_stops_the_candidate(self):
        # MASTER was shown in detail in the share. Changing its setting after confirmation
        # started (Change construction) stops the output, although the share-time
        # reproduction set itself does not move.
        store = self.history()
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )
        self.share("full", reveal_books={MASTER})
        path = self.util_plan()

        def change_reference(change):
            store.update(MASTER, {}, auto_disclosure="full")
            store.update(MASTER, {}, auto_disclosure="limited")
            return {e.number for e in change.edits}

        code, _seen = self.apply(path, choose=change_reference)
        self.assertEqual(code, 1)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertIn(MASTER, self.shared_text())

    def test_a_reference_changed_while_staging_stops_the_candidate(self):
        # The same change lands after the intent is recorded and the stage is written:
        # the recheck just before placement refuses it and no candidate is placed.
        store = self.history()
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )
        self.share("full", reveal_books={MASTER})
        path = self.util_plan()
        open_private = share.private_open

        def during_stage(p):
            if p.name == "manifest.json":
                store.update(MASTER, {}, auto_disclosure="full")
                store.update(MASTER, {}, auto_disclosure="limited")
            return open_private(p)

        with patch.object(share, "private_open", side_effect=during_stage):
            self.assertEqual(self.apply(path)[0], 1)
        self.assertEqual(
            store.db.execute("SELECT state FROM gas_candidate_intents ORDER BY rowid DESC LIMIT 1").fetchone(),
            ("ABORTED",),
        )
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_an_unselected_or_excluded_reference_change_does_not_stop_the_candidate(self):
        # MASTER was not shown in detail in the shared copy — masked because unselected in
        # an included file, or revealed only in an excluded file. Its setting change during
        # review is outside the reproduction set and must not stop the candidate.
        store = self.history()
        code = "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n" % MASTER
        for selected, reveal in ((None, ()), ({"lib/Util.gs"}, {MASTER})):
            with self.subTest(selected=selected):
                self.place({"Code.gs": code})
                self.share("full", selected=selected, reveal_books=reveal)
                self.assertEqual(gas_records.gas_disclosed_books(self.shared), [BOUND])
                self.assertNotIn(MASTER, self.shared_text("lib/Util.gs"))
                path = self.util_plan()

                def change_reference(change):
                    store.update(MASTER, {}, auto_disclosure="full")
                    store.update(MASTER, {}, auto_disclosure="limited")
                    return {e.number for e in change.edits}

                before = set(self.candidates())
                applied, _seen = self.apply(path, choose=change_reference)
                self.assertEqual(applied, 0, self.out.getvalue())
                self.assertEqual(
                    ((set(self.candidates()) - before).pop() / "lib/Util.gs").read_bytes(),
                    UTIL.replace("1;", "2;").encode(),
                )

    def test_an_old_release_without_a_recorded_set_is_refused_for_reshare(self):
        # A release recorded before the share-time set existed: neither the manifest nor the
        # private record carries it. The revealed set cannot be guessed from the stored
        # settings, so the candidate stops and the GAS must be shared again.
        store = self.history()
        store.update(BOUND, {}, auto_disclosure="full")
        store.update(MASTER, {}, auto_disclosure="full")
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )

        def review(project, sid, pseudonyms, full_books=None, **_):
            full_books.books.add(MASTER)
            bundle = share.prepare(project, sid, "full", pseudonyms, full_books)
            manifest = bundle.manifest
            bundle.manifest = lambda p: {
                k: v for k, v in manifest(p).items() if k not in ("revealed_books", "revealed_books_format")
            }
            return bundle

        real_receipt = gas_records.gas_receipt

        def old_receipt(folder, digest=None, originals=None, revealed_books=None):
            return real_receipt(folder, digest, originals)

        with (
            patch.object(share, "review", side_effect=review),
            patch.object(gas_records, "gas_receipt", side_effect=old_receipt),
        ):
            self.assertEqual(
                read.main(["request", "gas", "--project", self.project.name, "--id", BOUND]), 0, self.err.getvalue()
            )
        self.names = cell_exports.project_pseudonyms(self.project)
        self.shared = share.verify(self.project, BOUND, self.names)
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        self.assertIn(MASTER, self.shared_text())
        self.assertEqual(self.apply(self.util_plan())[0], 1)
        self.assertEqual(self.candidates(), [])
        self.assertIn("再現できません", self.out.getvalue())
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_reproduction_books_reject_an_inconsistent_recorded_set(self):
        self.history()
        marked = {"disclosure": "full", "revealed_books_format": share.REVEALED_BOOKS_FORMAT}
        books = gas._reproduction_books(marked, [MASTER])
        self.assertEqual(books, frozenset({MASTER}))
        # No expansion: a book missing from the record is not added from any current setting.
        books = gas._reproduction_books(marked, [])
        self.assertEqual(books, frozenset())
        # An old-format release (neither the identifier nor a recorded set) is
        # refused for re-sharing rather than judged from the stored limits.
        for manifest, recorded in (
            # New-format identifier with a missing or invalid record: refused outright,
            # never fell back to the old stored-limit judgement.
            (marked, None),
            (marked, "MASTER"),
            (marked, [MASTER, MASTER]),
            (marked, gas_records.INVALID_RECORDED_BOOKS),
            ({"disclosure": "limited", "revealed_books_format": share.REVEALED_BOOKS_FORMAT}, [MASTER]),
            ({"disclosure": "full", "revealed_books_format": "spsheet-gas-revealed-books-v0"}, [MASTER]),
            (
                {
                    "disclosure": "full",
                    "revealed_books_format": share.REVEALED_BOOKS_FORMAT,
                    "revealed_books": [MASTER],
                },
                [MASTER],
            ),
            # An explicit null format identifier is present-but-malformed, not the
            # old format: it must not fall back beside an old plain record either.
            ({"disclosure": "full", "revealed_books_format": None}, None),
            ({"disclosure": "full", "revealed_books_format": None}, [MASTER]),
            ({"disclosure": "full", "revealed_books_format": None}, gas_records.INVALID_RECORDED_BOOKS),
            ({"disclosure": "full", "revealed_books_format": 123}, [MASTER]),
            ({"disclosure": "full", "revealed_books_format": [share.REVEALED_BOOKS_FORMAT]}, None),
            # A recorded set on an unmarked old-format release is the reverse mismatch;
            # a raw book list in the public manifest is neither format. A private
            # record whose set is null or malformed arrives as the invalid marker
            # (never None), so it is refused here instead of taking the old path.
            ({"disclosure": "full"}, [MASTER]),
            ({"disclosure": "full"}, "MASTER"),
            ({"disclosure": "full"}, None),
            ({"disclosure": "full"}, gas_records.INVALID_RECORDED_BOOKS),
            ({"disclosure": "full", "revealed_books": [MASTER]}, None),
            ({"disclosure": "full", "revealed_books": None}, None),
        ):
            with self.assertRaises(ReviewError) as error:
                gas._reproduction_books(manifest, recorded)
            self.assertEqual(error.exception.reason, "gas_redaction_changed")

    def test_a_new_release_missing_its_recorded_set_is_not_fallen_back(self):
        # Marked new-format in the public manifest, but the private record was rewritten
        # to the plain old shape: the candidate stops instead of retrying the old judgement.
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )
        self.share("full", reveal_books={MASTER})
        self.assertEqual(gas_records.gas_disclosed_books(self.shared), sorted([BOUND, MASTER]))
        plain = gas_records.gas_originals(self.shared)
        path = self.shared.name
        with cell_exports._registry() as db, db:
            db.execute("UPDATE gas_originals SET files=? WHERE path=?", (json.dumps(plain), path))
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        self.assertEqual(self.apply(self.util_plan())[0], 1)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertIn(MASTER, self.shared_text())

    def test_a_null_recorded_books_is_not_the_old_plain_record(self):
        # A new-shape private record with revealed_books: null must not read back as
        # the old plain record (None), and the legacy accessors keep their names.
        plain = gas_records.gas_originals(self.shared)
        path = self.shared.name
        with cell_exports._registry() as db, db:
            db.execute(
                "UPDATE gas_originals SET files=? WHERE path=?",
                (json.dumps({"files": plain, "revealed_books": None}), path),
            )
        self.assertEqual(gas_records.gas_originals(self.shared), plain)
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        digests, books = gas_records.gas_originals_and_books(self.shared)
        self.assertEqual(digests, plain)
        self.assertIs(books, gas_records.INVALID_RECORDED_BOOKS)
        self.assertEqual(self.apply(self.util_plan())[0], 1)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        # The old plain record reads back as invalid too: no revealed set is guessed.
        with cell_exports._registry() as db, db:
            db.execute("UPDATE gas_originals SET files=? WHERE path=?", (json.dumps(plain), path))
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        self.assertEqual(gas_records.gas_originals_and_books(self.shared), (plain, gas_records.INVALID_RECORDED_BOOKS))

    def test_a_broken_original_record_is_refused_as_missing(self):
        for broken in ("{", None):
            with self.subTest(broken=broken), patch.object(gas_records, "_readonly_row", return_value=(broken,)):
                self.assertEqual(
                    gas_records.gas_originals_and_books(self.shared), (None, gas_records.INVALID_RECORDED_BOOKS)
                )

    def test_gas_originals_and_books_reads_the_record_once(self):
        real = gas_records._gas_original_record
        expected = real(self.shared)
        with patch.object(gas_records, "_gas_original_record", wraps=real) as loaded:
            digests, books = gas_records.gas_originals_and_books(self.shared)
        self.assertEqual(loaded.call_count, 1)
        self.assertEqual(digests, expected["files"])
        self.assertEqual(books, expected["revealed_books"])
        # The cell_exports names are aliases of the records module, not copies.
        self.assertIs(gas_records.gas_originals_and_books, gas_records.gas_originals_and_books)
        self.assertIs(gas_records.INVALID_RECORDED_BOOKS, gas_records.INVALID_RECORDED_BOOKS)

    def test_reproduction_judgment_is_the_records_modules(self):
        marked = {"disclosure": "full", "revealed_books_format": share.REVEALED_BOOKS_FORMAT}
        self.assertEqual(gas_records.reproduction_books(marked, [MASTER]), frozenset({MASTER}))
        self.assertEqual(gas_records.reproduction_books(marked, [MASTER]), gas._reproduction_books(marked, [MASTER]))
        with self.assertRaises(gas_records.RecordRefused) as error:
            gas_records.reproduction_books(marked, gas_records.INVALID_RECORDED_BOOKS)
        self.assertEqual(error.exception.reason, "gas_redaction_changed")

    def share_old_style(self, transform):
        # Publish through the real path with the manifest identifier rewritten and the
        # private record left in the plain old shape, as a rolled-back writer would.
        # Stored auto values stay "full", so a judgement from stored settings would
        # reproduce the share and export a candidate unless the malformed pairing
        # is refused.
        store = self.history()
        store.update(BOUND, {}, auto_disclosure="full")
        store.update(MASTER, {}, auto_disclosure="full")
        self.place(
            {
                "Code.gs": "function report() { return SpreadsheetApp.openById('%s').getSheetByName('顧客台帳'); }\n"
                % MASTER
            }
        )

        def review(project, sid, pseudonyms, full_books=None, **_):
            full_books.books.add(MASTER)
            bundle = share.prepare(project, sid, "full", pseudonyms, full_books)
            manifest = bundle.manifest
            bundle.manifest = lambda p: transform(manifest(p))
            return bundle

        real_receipt = gas_records.gas_receipt

        def old_receipt(folder, digest=None, originals=None, revealed_books=None):
            return real_receipt(folder, digest, originals)

        with (
            patch.object(share, "review", side_effect=review),
            patch.object(gas_records, "gas_receipt", side_effect=old_receipt),
        ):
            self.assertEqual(
                read.main(["request", "gas", "--project", self.project.name, "--id", BOUND]), 0, self.err.getvalue()
            )
        self.names = cell_exports.project_pseudonyms(self.project)
        self.shared = share.verify(self.project, BOUND, self.names)

    def test_a_manifest_with_an_explicit_null_format_is_not_an_old_release(self):
        self.share_old_style(lambda m: {**m, "revealed_books_format": None})
        manifest = json.loads((self.shared / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("revealed_books_format", manifest)
        self.assertIsNone(manifest["revealed_books_format"])
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        self.assertIn(MASTER, self.shared_text())
        self.assertEqual(self.apply(self.util_plan())[0], 1)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_a_private_record_with_null_books_is_not_an_old_release(self):
        self.share_old_style(lambda m: {k: v for k, v in m.items() if k != "revealed_books_format"})
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        plain = gas_records.gas_originals(self.shared)
        path = self.shared.name
        with cell_exports._registry() as db, db:
            db.execute(
                "UPDATE gas_originals SET files=? WHERE path=?",
                (json.dumps({"files": plain, "revealed_books": None}), path),
            )
        self.assertIs(gas_records.gas_disclosed_books(self.shared), gas_records.INVALID_RECORDED_BOOKS)
        digests, books = gas_records.gas_originals_and_books(self.shared)
        self.assertEqual(digests, plain)
        self.assertIs(books, gas_records.INVALID_RECORDED_BOOKS)
        self.assertIn(MASTER, self.shared_text())
        self.assertEqual(self.apply(self.util_plan())[0], 1)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)

    def test_a_structure_read_after_sharing_stops_the_change_and_names_the_cause(self):
        path = self.util_plan()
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
            (
                {"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('シート_0123456789abcdef0123')"},
                "置き換えられません",
            ),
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

    def test_a_hidden_value_can_be_replaced_by_text_that_shares_its_quotes(self):
        stored = "PropertiesService.getScriptProperties().getProperty('SLACK_TOKEN')"
        for new in (stored, "''", "'公開してよい値'"):
            with self.subTest(new):
                path = self.plan(
                    [
                        {
                            "file": "Code.gs",
                            "old": "const SLACK_TOKEN = '〈秘密〉';",
                            "new": f"const SLACK_TOKEN = {new};",
                        }
                    ]
                )
                code, seen = self.apply(path)
                self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
                self.assertEqual(seen["change"].edits[0].secrets_removed, 1)
                candidate = dict(seen["change"].composed.files)["Code.gs"].decode()
                self.assertEqual(candidate, CODE.replace(f"'{SLACK}'", new))
        self.assert_no_leak()

    def test_a_range_and_a_formula_on_a_hidden_sheet_can_be_changed(self):
        code = CODE.replace(
            "  return rows",
            """  sheet.getParent().getRange("'売上明細'!B2").setFormula('=SUM(売上明細!F2:F100)');
  return rows""",
        )
        self.place({"Code.gs": code})
        self.share()
        line = next(line for line in self.shared_text().splitlines() if "setFormula" in line)
        self.assertNotIn("売上明細", line)
        new = line.replace("!B2", "!B3").replace("F100", "F200") + " // 〈確認済み〉"
        code_, seen = self.apply(self.plan([{"file": "Code.gs", "old": line, "new": new}]))
        self.assertEqual(code_, 0, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(seen["change"].edits[0].hidden_removed, 0)
        self.assertEqual(
            dict(seen["change"].composed.files)["Code.gs"].decode(),
            code.replace("!B2", "!B3").replace("F100)');", "F200)'); // 〈確認済み〉"),
        )
        self.assert_no_leak()

    def test_text_shared_as_written_can_be_turned_into_a_comment(self):
        # A hidden value taken into the comment would be hidden in another way: that is still refused.
        old = "const SLACK_TOKEN = '〈秘密〉';"
        self.assert_hidden_edits_refused([{"file": "Code.gs", "old": old, "new": "// " + old}])
        line = "  return 1;"
        path = self.plan([{"file": "lib/Util.gs", "old": line, "new": "  // return 1;"}])
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue() + self.err.getvalue())
        candidate = (self.candidates()[-1] / "lib/Util.gs").read_text(encoding="utf-8")
        self.assertEqual(candidate, UTIL.replace(line, "  // return 1;"))
        self.assert_no_leak()

    def test_a_name_hidden_in_a_detailed_share_is_not_shown_by_a_comment(self):
        # A comment is shared as written, so it would show the tab of a book whose details were not chosen.
        code = f"const book = SpreadsheetApp.openById('{MASTER}');\n"
        code += "function read() {\n  return book.getSheetByName('顧客台帳');\n}\n"
        self.place({"lib/Util.gs": code})
        self.share("full")
        self.assertNotIn("顧客台帳", (self.shared / "lib/Util.gs").read_text(encoding="utf-8"))
        for old, new in (("  return book", "  // return book"), ("read() {\n", "read() { // ")):
            with self.subTest(new):
                self.assert_hidden_edits_refused([{"file": "lib/Util.gs", "old": old, "new": new}])

    def test_compose_refuses_a_selection_that_does_not_parse(self):
        path = self.plan(
            [
                {"file": "lib/Util.gs", "old": "function util() {", "new": "function util() {\n  if (x) {"},
                {"file": "lib/Util.gs", "old": "  return 1;\n}", "new": "  return 1;\n  }\n}"},
            ]
        )

        code, seen = self.apply(path, lambda _: {1})
        self.assertEqual(code, 1)
        self.assertIn("解析できません", seen["error"])
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertEqual(self.history().history()[0][2], "見送り")

    def test_invalid_drafts_are_refused_by_plan(self):
        drafts = [
            [{"file": "Code.gs", "old": "'", "new": '"'}],  # not unique
            [{"file": "../Code.gs", "old": "report", "new": "run"}],  # path
            [{"file": "index.html", "old": "<html>", "new": "<html lang=ja>"}],  # rebuilt by redaction
            [{"file": "appsscript.json", "new": "{}"}],
            [{"file": "lib/Util.gs", "new": "function x() {}"}],  # exists
            [{"file": "Code.gs", "old": "report", "new": "run"}, {"file": "Code.gs", "old": "report()", "new": "x"}],
        ]
        for number, edits in enumerate(drafts):
            with self.subTest(number=number):
                draft = self.project / "changes" / f"bad{number}.json"
                draft.write_text(json.dumps({"gas": self.label, "purpose": "x", "edits": edits}), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    write.main(
                        [
                            "plan",
                            "--project",
                            self.project.name,
                            "--changes",
                            draft.name,
                            "-o",
                            f"bad{number}.plan.json",
                        ]
                    )
                self.assertFalse((self.project / "changes" / f"bad{number}.plan.json").exists())

    def test_patch_mismatch_has_its_own_reason(self):
        for edit in ({"file": "Code.gs", "old": "missing", "new": "x"}, {"file": "Code.gs", "new": "x"}):
            plan = gas.GasPlan(gas.STANDALONE, "x", [edit])
            with self.subTest(edit=edit), self.assertRaises(ReviewError) as caught:
                gas.locate(plan, {"Code.gs": "report();"})
            self.assertEqual(caught.exception.reason, "gas_patch_mismatch")

    def test_declining_prohibiting_or_revoking_changes_nothing(self):
        path = self.util_plan()
        self.assertEqual(self.apply(path, lambda change: set())[0], 1)
        self.assertEqual(self.history().history()[0][2], "見送り")
        code, seen = self.apply(path, lambda change: set())
        self.assertEqual(code, 1)
        self.assertIn("change", seen)  # Same proposal reopened the human review.
        self.assertEqual(self.history().history()[0][2], "見送り")
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        store = self.history()

        def revoke(change):
            store.update(BOUND, {"gas_edit": ("禁止", 0)})
            return {1}

        with patch.object(
            gas,
            "review",
            side_effect=lambda change, on_export, _on_failure=None: on_export(change.compose(revoke(change)), 1),
        ):
            self.assertEqual(write.main(["retry", str(path)]), 1)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertEqual(store.rules(BOUND).get("gas_edit"), ("禁止", 0))
        retry_digest = store.db.execute(
            "SELECT digest FROM retry_attempts WHERE proposal_digest=? ORDER BY rowid DESC LIMIT 1",
            (engine.fingerprint(write.load_plan(path)),),
        ).fetchone()[0]
        self.assertEqual(
            store.db.execute("SELECT status FROM jobs WHERE digest=?", (retry_digest,)).fetchall(),
            [("候補出力前に拒否",)],
        )

        other = self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 5;"}])
        other_digest = engine.fingerprint(write.load_plan(other))
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(write.main(["apply", str(other)]), 1)
        self.assertEqual(
            store.db.execute("SELECT status FROM jobs WHERE digest=?", (other_digest,)).fetchall(),
            [("禁止",)],
            self.out.getvalue() + self.err.getvalue(),
        )
        with self.assertRaises(ValueError):
            store.update(BOUND, {"gas_edit": ("許可", 0)})

    def test_candidate_publish_failure_leaves_sources_unchanged(self):
        shared_before = self.shared_text()
        path = self.plan(
            [
                {"file": "Code.gs", "old": "getRange('A2:F')", "new": "getRange('A2:G')"},
                {"file": "extra/New.gs", "new": "function added() {}\n"},
                {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"},
            ]
        )
        with patch.object(gas.os, "rename", side_effect=OSError("synthetic")):
            code, seen = self.apply(path)
        self.assertEqual(code, 1)
        self.assertEqual(self.original().decode(), CODE)
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assertFalse((self.drop / "gas" / "extra").exists())
        self.assertEqual(self.shared_text(), shared_before)
        self.assertEqual(
            self.history().db.execute("SELECT state FROM attempts WHERE action='gas'").fetchall(),
            [("REJECTED_NOT_APPLIED",)],
            (
                self.out.getvalue()
                + self.err.getvalue()
                + repr(self.history().db.execute("SELECT * FROM gas_candidate_intents").fetchall())
                + repr(self.history().db.execute("SELECT digest,status FROM jobs").fetchall())
            ),
        )
        self.assertEqual(self.candidates(), [])
        self.assert_no_leak()

    def test_candidate_export_failure_is_not_retried_by_the_ai(self):
        path = self.util_plan()
        with patch.object(gas.Change, "export_candidate", side_effect=RuntimeError("synthetic")):
            self.assertEqual(self.apply(path)[0], 1)
        self.assertEqual(self.history().history()[0][2], "候補出力前に停止")
        self.assertEqual(self.apply(path)[0], 1)
        self.assertIn("受付済み", self.out.getvalue())
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(write.main(["retry", str(path)]), 1)

    def test_candidate_with_unconfirmed_history_is_not_recreated(self):
        path = self.util_plan()
        original_export = gas.Change.export_candidate

        def inspect_intent_before_output(
            change, changed, candidate_id, expected_digest=None, *, on_placed=None, artifact=None
        ):
            store = self.history()
            intent = store.gas_candidate_intent(
                store.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()[0]
            )
            self.assertEqual(intent, (candidate_id, expected_digest, change.release_id, "INTENT"))
            self.assertEqual(
                store.db.execute("SELECT state FROM attempts WHERE action='gas'").fetchone()[0], "DISPATCHING"
            )
            self.assertEqual(self.candidates(), [])
            return original_export(
                change, changed, candidate_id, expected_digest, on_placed=on_placed, artifact=artifact
            )

        with (
            patch.object(gas.Change, "export_candidate", new=inspect_intent_before_output),
            patch.object(access.Store, "finish_gas_candidate_intent", side_effect=OSError("synthetic")),
        ):
            self.assertEqual(self.apply(path)[0], 3)
        candidate = self.candidates()[-1]
        self.assertIn(b"return 2;", (candidate / "lib/Util.gs").read_bytes())
        self.assertEqual(
            self.history().db.execute("SELECT state,effect FROM attempts WHERE action='gas'").fetchall(),
            [("HISTORY_PENDING", "exported")],
        )
        intent = (
            self.history()
            .db.execute("SELECT state,candidate_id,candidate_digest FROM gas_candidate_intents")
            .fetchone()
        )
        self.assertEqual(intent, ("INTENT", candidate.name, gas._candidate_tree_digest(candidate)))
        with patch.object(gas, "review", side_effect=AssertionError):
            self.assertEqual(self.apply(path)[0], 1)
        self.assertEqual(len(self.candidates()), 1)

    def test_unshared_unparseable_source_does_not_block_shared_edit(self):
        self.place({"Unshared.gs": "function unfinished("})
        self.share()
        path = self.util_plan()
        code, _ = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue() + self.err.getvalue())
        self.assertEqual(len(self.candidates()), 1)

    def test_post_placement_read_failure_keeps_candidate_effect_after_restart(self):
        import sqlite3

        path = self.util_plan()
        with (
            patch.object(gas, "_candidate_tree_digest", side_effect=OSError("synthetic read fault")),
            patch.object(
                access.Store,
                "gas_candidate_intent",
                side_effect=sqlite3.OperationalError("synthetic ledger read fault"),
            ),
        ):
            code, seen = self.apply(path)
        self.assertEqual(code, 3)
        self.assertIn("配置されました", seen["message"])
        self.assert_one_candidate_after_restart(path)

    @staticmethod
    def fail_after_rename():
        rename = os.rename

        def place_then_fail(source, target):
            rename(source, target)
            raise OSError("synthetic post-placement error")

        return patch.object(gas.os, "rename", side_effect=place_then_fail)

    def test_rename_error_after_placement_is_not_reported_as_rejection(self):
        path = self.util_plan()
        with self.fail_after_rename():
            code, seen = self.apply(path)
        self.assertEqual(code, 3)
        self.assertIn("配置されました", seen["message"])
        self.assert_one_candidate_after_restart(path)

    def assert_one_candidate_after_restart(self, path):
        self.assertEqual(len(self.candidates()), 1)
        self.assertEqual(
            self.history().db.execute("SELECT state,effect FROM attempts WHERE action='gas'").fetchone(),
            ("HISTORY_PENDING", "exported"),
        )
        state = self.history()
        (attempt,) = state.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()
        self.assertEqual(state.gas_candidate_intent(attempt)[3], "INTENT")
        state.db.close()
        restarted = self.history(engine.Store)
        self.assertEqual(
            gas.process(restarted, write.load_plan(path), self.project.name, retry=True).status, "duplicate"
        )
        self.assertEqual(len(self.candidates()), 1)

    def test_rename_error_with_unverifiable_placement_remains_unknown(self):
        path = self.util_plan()
        with (
            self.fail_after_rename(),
            patch.object(gas, "_candidate_tree_digest", side_effect=OSError("synthetic read fault")),
        ):
            code, seen = self.apply(path)
        self.assertEqual(code, 3)
        self.assertEqual(len(self.candidates()), 1)
        self.assertIn("照合できません", seen["message"])
        state = self.history()
        self.assertEqual(
            state.db.execute("SELECT state,effect FROM attempts WHERE action='gas'").fetchone(), ("UNKNOWN", "unknown")
        )
        (attempt,) = state.db.execute("SELECT attempt_id FROM attempts WHERE action='gas'").fetchone()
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

        path = self.util_plan()
        proposal = write.load_plan(path)
        with patch.object(
            gas, "review", side_effect=lambda change, on_export, _on_failure=None: on_export(change.compose({1}), 1)
        ):
            code, message = server.dispatch(
                text_request({"write": asdict(proposal), "review": True, "project": self.project.name, "file": None})
            )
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
            {
                "file": "Code.gs",
                "old": "  return rows.filter",
                "new": f"  PropertiesService.getScriptProperties().getProperty('{team}');\n  return rows.filter",
            },
            # Indirectly: an existing hidden constant given a role whose text the redaction keeps.
            {
                "file": "Code.gs",
                "old": "  return rows.filter",
                "new": "  PropertiesService.getScriptProperties().getProperty(TEAM);\n  return rows.filter",
            },
            {"file": "lib/Use.gs", "new": "function use() {\n  return ScriptApp.newTrigger(TEAM);\n}\n"},
        ]
        self.assert_hidden_edits_refused(cases)
        # Kept inside a string where the redaction hides it again, the same label is fine.
        path = self.plan(
            [
                {
                    "file": "Code.gs",
                    "old": "  return rows.filter",
                    "new": f"  Logger.log('{team}');\n  return rows.filter",
                }
            ]
        )
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertNotIn("Logger.log('tokyoSales')", self.original().decode())
        self.assertNotIn("Logger.log('tokyoSales')", self.shared_text())
        self.assertIn("Logger.log('tokyoSales')", (self.candidates()[-1] / "Code.gs").read_text(encoding="utf-8"))
        self.assert_no_leak()

    def test_partial_or_relocated_reveals_are_refused(self):
        self.place(
            {
                "lib/Extra.gs": "const NOTE = 'Sales!B2';\nconst OWNER = 'osakaTeam';\nfunction extra(sheet) {\n"
                "  return PropertiesService.getScriptProperties().getProperty('osakaTeam');\n}\n"
            }
        )
        self.share()
        self.assertNotIn("Sales", self.shared_text("lib/Extra.gs"))
        cases = [
            # Part of a hidden value becomes visible: the cell of 'Sales!B2' once it is used as a range.
            {
                "file": "lib/Extra.gs",
                "old": "  return PropertiesService",
                "new": "  sheet.getRange(NOTE);\n  return PropertiesService",
            },
            # The value was visible elsewhere; moving it shows which hidden constant holds it.
            {"file": "lib/Extra.gs", "old": "getProperty('osakaTeam')", "new": "getProperty(OWNER)"},
        ]
        self.assert_hidden_edits_refused(cases)

    def test_range_edits_require_quotes_for_special_tab_names(self):
        names = cell_exports.project_pseudonyms(self.project)
        names.remember(
            BOUND,
            {
                "sheets": [
                    {"sheet_id": 10, "name": "2026-04"},
                    {"sheet_id": 11, "name": "重要!集計"},
                ]
            },
        )
        cell_exports.save_index(self.project, names)
        source = (
            "function read() {\n"
            "  const ss = SpreadsheetApp.getActiveSpreadsheet();\n"
            "  const a = ss.getSheetByName('2026-04');\n"
            "  const b = ss.getSheetByName('重要!集計');\n"
            "  const v = ss.getRange(\"'2026-04'!B2\").getValue();\n"
            "  return [a, b, v];\n"
            "}\n"
        )
        self.place({"lib/Ranges.gs": source})
        self.share()
        month = names.sheet(BOUND, "2026-04")
        important = names.sheet(BOUND, "重要!集計")
        shared = self.shared_text("lib/Ranges.gs")
        self.assertIn(f"ss.getRange(\"'{month}'!B2\")", shared)
        # Unquoted range references to tabs containing '-' or '!' must be refused.
        self.assert_hidden_edits_refused(
            [
                {
                    "file": "lib/Ranges.gs",
                    "old": "  return [a, b, v];",
                    "new": f'  ss.getRange("{month}!B2:D10");\n  return [a, b, v];',
                },
                {
                    "file": "lib/Ranges.gs",
                    "old": "  return [a, b, v];",
                    "new": f'  ss.getRange("{important}!B2:D10");\n  return [a, b, v];',
                },
            ]
        )
        # Properly quoted range references are restored with quotes intact.
        path = self.plan(
            [
                {
                    "file": "lib/Ranges.gs",
                    "old": "  return [a, b, v];",
                    "new": f"  ss.getRange(\"'{month}'!B2:D10\");\n  ss.getRange(\"'{important}'!C3:E5\");\n  return [a, b, v];",
                }
            ]
        )
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        exported = (self.candidates()[-1] / "lib/Ranges.gs").read_text(encoding="utf-8")
        self.assertIn("ss.getRange(\"'2026-04'!B2:D10\");", exported)
        self.assertIn("ss.getRange(\"'重要!集計'!C3:E5\");", exported)
        self.assert_no_leak()

    def test_values_that_cannot_be_restored_are_shown_to_the_person_not_answered_to_the_ai(self):
        team = self.label_of("TEAM")
        path = self.plan(
            [
                {"file": "lib/Util.gs", "old": "return 1;", "new": "return '〈秘密〉';"},
                {
                    "file": "lib/Util.gs",
                    "old": "function util() {",
                    "new": f"function util() {{\n  Logger.log('{team}');",
                },
            ]
        )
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
        path = self.plan(
            [
                {"file": "lib/Util.gs", "old": "1;", "new": "1; a();"},
                {"file": "lib/Util.gs", "old": "\n}", "new": " b();\n}"},
            ]
        )
        code, seen = self.apply(path)
        self.assertEqual(code, 0, self.out.getvalue())
        self.assertIn(b"return 1; a(); b();\n}", (self.candidates()[-1] / "lib/Util.gs").read_bytes())
        # No single edit's diff shows the combined line; the person sees it from the candidate bytes.
        change = seen["change"]
        self.assertFalse(any("a(); b();" in line for edit in change.edits for line in change.preview(edit)))
        lines = list(change.compose({1, 2}).lines(change.raw, {"lib/Util.gs"}))
        self.assertIn("+  return 1; a(); b();", lines)
        self.assertIn("-  return 1;", lines)
        self.assertEqual(list(change.composed.lines(change.raw, {"Code.gs"})), [])

    def test_candidate_export_does_not_publish_or_rewrite_shared_sources(self):
        before = self.shared_text("lib/Util.gs")
        path = self.util_plan()
        with patch.object(share, "prepare", side_effect=AssertionError):
            self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertEqual(self.shared_text("lib/Util.gs"), before)
        self.assertEqual(self.original("lib/Util.gs"), UTIL.encode())
        self.assertIn(b"return 2;", (self.candidates()[-1] / "lib/Util.gs").read_bytes())
        self.assert_no_leak()

    def test_candidate_is_private_and_does_not_depend_on_share_permission(self):
        store = self.history()
        store.update(BOUND, {"gas": ("禁止", 0)})
        path = self.util_plan()
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertTrue(self.candidates())
        self.assertEqual(self.shared_text("lib/Util.gs"), "function util() {\n  return 1;\n}\n")

    def test_a_failure_in_the_window_is_not_recorded_as_declined(self):
        tk_root().destroy()
        path = self.util_plan()

        def operate(root):
            root.update()  # composing the initial selection fails inside the window
            self.assertNotIn("execute", [w.winfo_name() for w in widgets(root)])

        with patch.object(gas.Change, "compose", side_effect=RuntimeError("synthetic " + SLACK)):
            code = run_with_driver(operate, lambda: write.main(["apply", str(path)]))
        self.assertEqual(code, 1)
        self.assertIn("候補出力前に停止しました", self.out.getvalue())
        self.assertEqual(self.history().history()[0][2], "候補出力前に停止")
        self.assertEqual(self.original("lib/Util.gs").decode(), UTIL)
        self.assert_no_leak()

    def test_standalone_scripts(self):
        folder = share.ensure_folder(self.project)
        (folder / "gas" / "Main.gs").write_text("function main() {\n  return 'x';\n}\n", encoding="utf-8")

        def review(project, sid, pseudonyms, full_books=None, **_):
            return share.prepare(project, sid, "limited", pseudonyms, full_books)

        with patch.object(share, "review", side_effect=review):
            self.assertEqual(read.main(["request", "gas", "--project", self.project.name, "--standalone"]), 0)
        path = self.plan(
            [{"file": "Main.gs", "old": "function main() {", "new": "function start() {"}], gas_label=share.STANDALONE
        )
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn("function main()", (folder / "gas" / "Main.gs").read_text(encoding="utf-8"))
        self.assertIn("function start()", (self.candidates()[-1] / "Main.gs").read_text(encoding="utf-8"))

    def test_named_scripts_with_identical_code_cannot_exchange_manifests(self):
        def review(project, sid, pseudonyms, full_books=None, *, standalone, **_):
            return share.prepare(project, sid, "limited", pseudonyms, full_books, standalone=standalone)

        labels = [share.standalone_label(name) for name in ("集計1", "集計2")]
        for name, label in zip(("集計1", "集計2"), labels):
            folder = share.ensure_folder(self.project, standalone=label)
            (folder / "gas" / "Util.gs").write_text(UTIL, encoding="utf-8")
            args = ["request", "gas", "--project", self.project.name, "--standalone", name]
            with patch.object(share, "review", side_effect=review):
                self.assertEqual(read.main(args), 0)
            self.assertEqual(read.main([*args, "--verify"]), 0)
        edits = [{"file": "Util.gs", "old": "return 1;", "new": "return 2;"}]
        first = gas.with_base(self.project, gas.GasPlan(labels[0], "合成", edits))
        with self.assertRaises(ReviewError) as error:
            gas.with_base(self.project, gas.GasPlan(labels[1], "合成", edits, first.manifest))
        self.assertEqual(error.exception.reason, "gas_plan_stale")

    def test_named_standalone_scripts_are_shared_and_changed_separately(self):
        unnamed = share.ensure_folder(self.project)
        named = share.ensure_folder(self.project, standalone=share.standalone_label("フォームA"))
        self.assertNotEqual(unnamed, named)
        (unnamed / "gas" / "Main.gs").write_text("function other() {\n  return 'y';\n}\n", encoding="utf-8")
        (named / "gas" / "Main.gs").write_text("function main() {\n  return 'x';\n}\n", encoding="utf-8")

        def review(project, sid, pseudonyms, full_books=None, *, standalone, **_):
            return share.prepare(project, sid, "limited", pseudonyms, full_books, standalone=standalone)

        with patch.object(share, "review", side_effect=review):
            for args in (["--standalone"], ["--standalone", "フォームA"]):
                self.assertEqual(read.main(["request", "gas", "--project", self.project.name, *args]), 0)
        label = "独立型スクリプト-フォームa"  # case and width are folded: Windows paths ignore case
        self.assertEqual(share.standalone_label("フォームＡ"), label)
        self.assertTrue((self.project / "sources" / label / "releases").is_dir())
        self.assertTrue((self.project / "sources" / share.STANDALONE / "releases").is_dir())
        path = self.plan(
            [{"file": "Main.gs", "old": "function main() {", "new": "function start() {"}], gas_label=label
        )
        self.assertEqual(self.apply(path)[0], 0, self.out.getvalue())
        self.assertIn("function start()", (self.candidates()[-1] / "Main.gs").read_text(encoding="utf-8"))
        self.assertIn("function main()", (named / "gas" / "Main.gs").read_text(encoding="utf-8"))
        # The unnamed release was not used: its file has no main() to replace.
        self.assertIn("function other()", (unnamed / "gas" / "Main.gs").read_text(encoding="utf-8"))
        for bad in ("../x", "a/b", "-x", "x" * 41):
            with self.assertRaises(ValueError):
                share.standalone_label(bad)
        self.assertFalse(share.is_standalone("独立型スクリプト-../x"))
        self.assertNotEqual(read.main(["request", "gas", "--project", self.project.name, "--standalone", "../x"]), 0)

    def test_candidate_digest_matches_a_tree_that_kept_another_folder_spelling(self):
        reviewed = {"Sub/A.gs": b"a", "sub/B.gs": b"b", "sub/a.gs": b"c"}
        placed = {"Sub/A.gs": b"a", "Sub/B.gs": b"b", "Sub/a.gs": b"c"}
        digest = gas._candidate_digest(reviewed.items())
        self.assertEqual(gas._candidate_digest(placed.items()), digest)
        for changed in ({"Sub/b.gs": b"b"}, {"Other/B.gs": b"b"}):
            other = {name: body for name, body in placed.items() if name != "Sub/B.gs"} | changed
            self.assertNotEqual(gas._candidate_digest(other.items()), digest)

    def test_a_costly_comparison_stays_within_its_budget_and_complete(self):
        line = ["x", " ", "=", " ", "x", ";", "\n"]
        lines, words = line * 6000, [word for i in range(4000) for word in (f"a{i}", " ")]
        repeated = ["x", "=", "x", ";"] * 2000
        spent = []

        class Counted(gas._Matcher):
            def find_longest_match(self, *place):
                found = super().find_longest_match(*place)  # raises before the work when it exceeds the budget
                spent.append(self.costs[place[1]] - self.costs[place[0]])
                return found

        for name, before, after in (
            ("lines", lines, ["first", *lines[1:21000], "middle", *lines[21000:-2], "last", "\n"]),
            ("one line", ["first", *repeated, "last"], ["other", *repeated, "end"]),
            ("different words", words, [word.replace("a", "b") for word in words]),
        ):
            with self.subTest(name), patch.object(gas, "_Matcher", Counted):
                spent.clear()
                regions = gas._changes(before, after)
                # One budget by token, then one by line and inside the lines.
                self.assertLessEqual(sum(spent), 2 * gas.MAX_DIFF_WORK)
                rebuilt, position = [], 0
                for i1, i2, j1, j2 in regions:
                    rebuilt += before[position:i1] + after[j1:j2]
                    position = i2
                self.assertEqual(rebuilt + before[position:], after)
                with self.assertRaises(gas._TooLarge):
                    gas._changes(before, after, lambda start, end: False)

    def test_a_costly_edit_is_applied_unless_it_covers_hidden_text(self):
        with patch.object(gas, "MAX_DIFF_WORK", 0):
            self.assertEqual(
                self.apply(self.plan([{"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"}]))[0], 0
            )
            start, end = (self.shared_text().index(name) for name in ("const SHEET", ";\n\nfunction report"))
            old = self.shared_text()[start:end]
            covering = {"file": "Code.gs", "old": old, "new": old.replace("const ", "let ")}
            with self.assertRaisesRegex(ReviewError, "分けて"):
                plan = gas.with_base(self.project, gas.GasPlan(self.label, "合成", [covering]))
                gas.Change(self.history(engine.Store), self.project, plan, self.names)

    def test_gas_change_unsaved_items(self):
        self.assertEqual(gas.gas_change_unsaved_items({1, 2}, {1, 2}), ())
        self.assertEqual(gas.gas_change_unsaved_items({1, 2}, {1}), ("選択の変更",))
        # Rejected edits are already persisted and excluded from selection diffs.
        self.assertEqual(gas.gas_change_unsaved_items({1, 2}, {2}, vetoed={1}), ())
        self.assertEqual(
            gas.gas_change_unsaved_items({1, 2}, {1}, feedback_texts=("メモ",), feedback_sent=False),
            ("選択の変更", "AIへのメッセージ"),
        )
        self.assertEqual(
            gas.gas_change_unsaved_items({1, 2}, {1}, feedback_texts=("メモ",), feedback_sent=True),
            ("選択の変更",),
        )

    def test_gas_change_review_discard_and_post_export(self):
        import tkinter as tk
        from tkinter import ttk

        from spsheet_core import feedback as feedback_module
        from tk_support import find_named, pump, raise_first, tk_root, widgets

        tk_root().destroy()
        path = self.plan(
            [
                {"file": "lib/Util.gs", "old": "return 1;", "new": "return 2;"},
                {"file": "lib/Extra.gs", "new": "function extra() { return 0; }\n"},
            ]
        )
        store = self.history(engine.Store)
        plan = write.load_plan(path)
        change = gas.Change(store, self.project, plan, self.names)
        errors = []
        exported = []
        original_mainloop = tk.Tk.mainloop
        self.addCleanup(feedback_module.messages.reset, feedback_module.messages.set(None))

        def drive(shell_self):
            root = shell_self.root
            root.report_callback_exception = lambda *args: errors.append(args[1] if len(args) > 1 else args)

            def script():
                try:
                    pump(root, 4)
                    if os.environ.get("SPSHEET_CAPTURE_TK") == "1" and os.name == "nt":
                        from tk_screenshot import capture_tk_window

                        root.title("spsheet-test-gas-review")
                        root.geometry("1200x820")
                        pump(root, 4)
                        capture_tk_window(root, "gas-review.png")
                    # Uncheck edit 2 and enter an AI message.
                    # One box per edit, in proposal order.
                    checkbox = [w for w in widgets(root) if isinstance(w, ttk.Checkbutton)][1]
                    var_name = str(checkbox.cget("variable"))
                    checkbox.invoke()
                    self.assertFalse(bool(root.tk.getboolean(root.getvar(var_name))))
                    find_named(root, "feedback").invoke()
                    msg_entry = next(w for w in widgets(root) if type(w) is ttk.Entry)
                    msg_entry.insert(0, "理由メモ")
                    self.assertEqual(msg_entry.get(), "理由メモ")
                    pump(root, 2)

                    # Esc asks once (default Cancel) and preserves both selection and message on cancel.
                    with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
                        shell_self._request_escape()
                    self.assertEqual(ask.call_count, 1)
                    self.assertEqual(ask.call_args.kwargs["default"], "cancel")
                    self.assertIn("選択の変更", ask.call_args.args[1])
                    self.assertIn("AIへのメッセージ", ask.call_args.args[1])
                    self.assertFalse(bool(root.tk.getboolean(root.getvar(var_name))))
                    self.assertEqual(msg_entry.get(), "理由メモ")

                    # Explicit decline excludes the sent message and asks once.
                    with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
                        find_named(root, "decline").invoke()
                    self.assertEqual(ask.call_count, 1)
                    lost_line = ask.call_args.args[1].splitlines()[0]
                    self.assertIn("選択の変更", lost_line)
                    self.assertNotIn("AIへのメッセージ", lost_line)
                    self.assertIn("送信されます", ask.call_args.args[1])

                    # Modal child open: Esc yields to the child without confirming discard on parent.
                    child = tk.Toplevel(root)
                    with patch("tkinter.messagebox.askokcancel") as ask:
                        shell_self._request_escape()
                    ask.assert_not_called()
                    child.destroy()
                    pump(root, 2)

                    # Exporting marks the screen committed; subsequent Esc closes with no prompt.
                    find_named(root, "execute").invoke()
                    pump(root, 3)
                    self.assertEqual(len(exported), 1)
                    # A message typed after the export could never reach the AI.
                    self.assertFalse(msg_entry.winfo_ismapped())
                    self.assertTrue(find_named(root, "feedback").instate(["disabled"]))
                    with patch("tkinter.messagebox.askokcancel") as ask:
                        shell_self._request_escape()
                    ask.assert_not_called()
                except Exception as exc:
                    errors.append(exc)
                    try:
                        root.destroy()
                    except tk.TclError:
                        pass

            root.after(200, script)
            root.after(15000, lambda: (errors.append(TimeoutError("gas review still open")), root.destroy()))
            original_mainloop(root)

        def on_export(changed, count):
            exported.append((changed.selection, count))
            return "出力済み（合成）"

        from spsheet_core.task_shell import TaskReviewShell

        with patch.object(TaskReviewShell, "wait", drive):
            gas.review(change, on_export)
        raise_first(errors)


if __name__ == "__main__":
    unittest.main()
