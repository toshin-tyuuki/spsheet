"""フォルダの走査と案件への一括共有の契約．通信と許可データは合成物だけを使う．"""

import json
import os
import re
import shutil
import sqlite3
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from offline import OfflineProject
from spsheet_auto import inventory, inventory_share
from spsheet_core import access, projects
from spsheet_get.cli import read_main
from spsheet_get.redact import Pseudonyms
from spsheet_get.secret_text import OMITTED, Cleaner

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
ROOT, SUB, EMPTY = "folderRoot000000000001", "folderSub0000000000002", "folderEmpty00000000003"
BOOK, BANNED = "bookAlpha1234567890abcd", "bookBanned1234567890abc"
EXTERNAL = "bookExternal1234567890a"
FORM, STANDALONE = "formAlpha1234567890abcd", "gasAlone1234567890abcde"
BOUND, BANNED_GAS, OUTSIDE = "gasBound1234567890abcde", "gasBanned1234567890abcd", "gasOutside1234567890abc"
TOKEN = "xoxb-" + "123456789012-synthetic"


def drive(ident, name, mime, parent, **extra):
    return {"id": ident, "name": name, "mimeType": mime, "parents": [parent], "modifiedTime": "2026-12-01", **extra}


class Drive:
    """2階層のフォルダと，その中のブック2件，フォーム，GASを返す合成の接続．"""

    def __init__(self):
        self.calls = []
        self.children = {
            ROOT: [
                drive(SUB, "下位/月次 Shift2026_Return_Forms", inventory.FOLDER_MIME, ROOT),
                drive(EMPTY, "空", inventory.FOLDER_MIME, ROOT),
                drive(BOOK, "売上台帳", inventory.SPREADSHEET_MIME, ROOT),
                drive("shortcut1", "別の場所", inventory.SHORTCUT_MIME, ROOT, shortcutDetails={"targetId": EXTERNAL}),
                drive("pdf1", "資料", "application/pdf", ROOT),
            ],
            SUB: [
                drive(BANNED, "禁止された台帳", inventory.SPREADSHEET_MIME, SUB),
                drive(FORM, "申込", inventory.FORM_MIME, SUB),
                drive(STANDALONE, "独立GAS", inventory.SCRIPT_MIME, SUB),
            ],
        }

    def get_json(self, url, params):
        self.calls.append((url, dict(params)))
        if url.endswith("/drive/v3/files"):
            parents = re.findall(r"'([^']+)' in parents", params["q"])
            return {"files": [entry for parent in parents for entry in self.children.get(parent, ())]}
        ident = url.rsplit("/", 1)[1]
        if "/drive/v3/files/" in url:
            return {"id": ident, "name": "部門共有", "mimeType": inventory.FOLDER_MIME}
        if "/spreadsheets/" in url:
            return self.book(ident, params)
        if "/forms/" in url:
            return {
                "formId": ident,
                "linkedSheetId": BOOK,
                "info": {"title": "申込"},
                "items": [{"itemId": "1a", "title": "氏名"}],
            }
        if url.endswith("/content"):
            ident = url.split("/")[-2]
            code = f"function run() {{ const token = '{TOKEN}'; SpreadsheetApp.openById('{EXTERNAL}'); }} // 担当メモ"
            return {"scriptId": ident, "files": [{"name": "main", "type": "SERVER_JS", "source": code}]}
        parent = {BOUND: BOOK, BANNED_GAS: BANNED, OUTSIDE: "elsewhere"}.get(ident)
        return {"scriptId": ident, "title": f"GAS {ident}", "parentId": parent, "updateTime": "2026-12-01"}

    @staticmethod
    def book(ident, params):
        props = {
            "sheetId": 0,
            "title": "明細",
            "index": 0,
            "sheetType": "GRID",
            "gridProperties": {"rowCount": 3, "columnCount": 2, "frozenRowCount": 1},
        }
        sheet = {"properties": props}
        if "stringValue" in params["fields"]:
            sheet["data"] = [{"rowData": [{"values": [{"effectiveValue": {"stringValue": "担当者"}}]}]}]
        elif "ranges" in params:
            formula = f'=IMPORTRANGE("{EXTERNAL}","明細!A1")&"{TOKEN}"'
            sheet["data"] = [{"rowData": [{}, {"values": [{"userEnteredValue": {"formulaValue": formula}}]}]}]
        return {"spreadsheetId": ident, "properties": {"title": "台帳", "locale": "ja_JP"}, "sheets": [sheet]}


class FolderTest(OfflineProject):
    now = NOW

    def scan(self, transport=None, *options):
        transport = transport or Drive()
        self.now += timedelta(seconds=1)
        argv = ["--folder", f"https://drive.google.com/drive/folders/{ROOT}?usp=sharing", "--without-executions"]
        for ident in (BOUND, BANNED_GAS, OUTSIDE):
            argv += ["--script-id", ident]
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors:
            code = inventory.main(
                [*argv, *options],
                credentials_loader=lambda *_a, **_k: object(),
                transport_factory=lambda _credentials: transport,
                now=self.now,
            )
        self.assertEqual((code, errors.getvalue()), (0, ""))
        latest = max((self.home / "inventory").glob("inventory-*.json"))
        return json.loads(latest.read_text(encoding="utf-8")), transport

    def share(self, *answers):
        return self.share_with(iter(answers))

    def share_with(self, remaining):

        def ask(_prompt):
            try:
                return next(remaining)
            except StopIteration:
                raise EOFError from None

        args = type("Args", (), {"project": self.project, "file": None})
        return inventory_share.run(args, input_fn=ask)

    def shared(self):
        return sorted((self.project / "data").iterdir())

    def test_scan_keeps_the_folder_tree_and_reads_only_what_is_inside(self):
        result, transport = self.scan()
        folders = {entry["id"]: (entry["parentId"], entry["path"]) for entry in result["folder"]["folders"]}
        self.assertEqual(
            folders,
            {
                ROOT: (None, "部門共有"),
                SUB: (ROOT, "部門共有/下位/月次 Shift2026_Return_Forms"),
                EMPTY: (ROOT, "部門共有/空"),
            },
        )
        self.assertEqual(result["folder"]["otherFiles"], {"application/pdf": 1})
        self.assertEqual(result["forms"][0]["path"], "部門共有/下位/月次 Shift2026_Return_Forms")
        self.assertEqual({p["scriptId"] for p in result["scriptProjects"]}, {BOUND, BANNED_GAS})
        self.assertEqual(result["summary"]["script_ids_outside_folder"], 1)
        read = " ".join(url for url, _ in transport.calls if "/drive/" not in url and not url.endswith(OUTSIDE))
        self.assertNotIn(OUTSIDE, read)
        self.assertNotIn(EXTERNAL, read)
        relations = {(e["fromId"], e["relation"], e["toId"]) for e in result["relations"]}
        self.assertNotIn(None, {source for source, _, _ in relations})
        self.assertLessEqual(
            {
                (BOOK, "IMPORTRANGE", EXTERNAL),
                (FORM, "responsesTo", BOOK),
                (BOUND, "boundTo", BOOK),
                (STANDALONE, "openById", EXTERNAL),
            },
            relations,
        )

    def test_reuse_needs_the_saved_content(self):
        first, _ = self.scan()
        content = {(c["kind"], c["id"]): c["content"] for c in first["relationChecks"]}
        (self.home / "inventory/contents" / content["script", STANDALONE]).unlink()
        second, transport = self.scan(None, "--reuse")
        reused = {(c["kind"], c["id"]) for c in second["relationChecks"] if c.get("reused")}
        self.assertEqual(reused, set(content) - {("script", STANDALONE), ("form", FORM)})
        self.assertEqual(
            {c["content"] for c in second["relationChecks"] if c["kind"] == "spreadsheet"},
            {name for (kind, _), name in content.items() if kind == "spreadsheet"},
        )
        self.assertFalse(any("/spreadsheets/" in url for url, _ in transport.calls))

    def test_reuse_alone_resumes_the_last_scan_without_new_permissions(self):
        def resume(*options):
            scopes = []
            self.now += timedelta(seconds=1)
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                code = inventory.main(
                    ["--reuse", *options],
                    credentials_loader=lambda *_a, **kwargs: scopes.extend(kwargs["scopes"]),
                    transport_factory=lambda _credentials: Drive(),
                    now=self.now,
                )
            latest = max((self.home / "inventory").glob("inventory-*.json"))
            return code, scopes, json.loads(latest.read_text(encoding="utf-8")), latest

        first, _ = self.scan()
        saved = max((self.home / "inventory").glob("inventory-*.json"))
        del first["source"]["executions"]  # 1.1.0の結果には記録がない．
        saved.write_text(json.dumps(first), encoding="utf-8")
        for options in ((), ("--folder", ROOT)):
            code, scopes, result, _ = resume(*options)
            self.assertEqual((code, result["source"]["folderId"]), (0, ROOT))
            self.assertTrue(scopes)
            self.assertFalse(set(scopes) & set(inventory.EXECUTION_SCOPES))
            self.assertGreater(result["summary"]["relation_reused"], 0)
            if not options:
                self.assertEqual({p["scriptId"] for p in result["scriptProjects"]}, {BOUND, BANNED_GAS})

        # 一部だけを調べた結果からは，範囲を広げずに止まる．
        *_, result, latest = resume()
        del result["source"]["folderId"]
        result["relationChecks"] = result["relationChecks"][:1]
        latest.write_text(json.dumps(result), encoding="utf-8")
        code, scopes, _, after = resume()
        self.assertEqual((code, scopes, after), (1, [], latest))

    def test_an_older_scan_keeps_its_structure_and_reads_only_the_headings_again(self):
        def older(result):
            """見出しの決め方が古い版の結果に書き換える．"""
            result["source"]["relationVersion"] = 5
            for check in result["relationChecks"]:
                if check["kind"] == "spreadsheet":
                    data = json.loads(inventory.read_content(check["content"]))
                    del data["spreadsheets"][0]["sheets_without_headers"]
                    data["spreadsheets"][0]["headers"] = [{"sheet": "明細", "cell": "A1", "value": "古い見出し"}]
                    check["content"] = inventory.save_content(json.dumps(data)).name
            latest = max((self.home / "inventory").glob("inventory-*.json"))
            latest.write_text(json.dumps(result), encoding="utf-8")
            return result

        def books(result):
            return {
                check["id"]: json.loads(inventory.read_content(check["content"]))["spreadsheets"][0]
                for check in result["relationChecks"]
                if check["kind"] == "spreadsheet"
            }

        class Offline(Drive):
            def book(self, ident, params):
                raise inventory.InventoryError("合成の失敗", 503)

        first, _ = self.scan()
        relations, expected = first["relations"], books(first)
        before = older(first)
        # 上限で読まなかったときも，読めなかったときも，前回の構造と関係は失わない．
        for options in (("--max-targets", "0"), ()):
            self.now += timedelta(seconds=1)
            with self.subTest(options):
                result = inventory.collect_inventory(
                    Offline(),
                    [BOUND, BANNED_GAS, OUTSIDE],
                    executions=False,
                    now=self.now,
                    folder=ROOT,
                    all_forms=True,
                    all_sheets=True,
                    all_gas=True,
                    previous=before,
                    max_targets=0 if options else None,
                )
                self.assertEqual(result["summary"]["headings_failed"], 2)
                self.assertEqual(books(result), books(before))
                self.assertLessEqual(
                    {json.dumps(e) for e in relations if e["fromKind"] == "spreadsheet"},
                    {json.dumps(e) for e in result["relations"]},
                )
        second, transport = self.scan(None, "--reuse")
        read = [params["fields"] for url, params in transport.calls if "/spreadsheets/" in url]
        self.assertEqual(len(read), 4)  # 2ブックの手がかりと見出し．数式は読まない．
        self.assertFalse(any("formulaValue" in fields for fields in read))
        self.assertFalse(any(url.endswith("/content") for url, _ in transport.calls))
        self.assertEqual(books(second), expected)
        self.assertEqual(second["relations"], relations)

    def test_a_damaged_saved_content_is_read_again_and_repaired(self):
        first, _ = self.scan()
        content = {(c["kind"], c["id"]): c["content"] for c in first["relationChecks"]}
        damaged = self.home / "inventory/contents" / content["script", STANDALONE]
        original = damaged.read_bytes()
        damaged.write_bytes(b"{}")
        second, _ = self.scan(None, "--reuse")
        self.assertNotIn(STANDALONE, {c["id"] for c in second["relationChecks"] if c.get("reused")})
        self.assertEqual(damaged.read_bytes(), original)

    def test_each_script_is_checked_once_even_with_executions(self):
        transport = Drive()
        inventory.collect_inventory(transport, [BOUND], executions=True, now=NOW, folder=ROOT)
        urls = [url for url, _ in transport.calls]
        self.assertEqual(sum(url.endswith(f"/projects/{BOUND}") for url in urls), 1)
        self.assertTrue(any(url.endswith(f"/projects/{BOUND}/metrics") for url in urls))

    def test_the_id_of_an_omitted_file_is_hidden_even_when_it_looks_like_a_word(self):
        clean = Cleaner(Pseudonyms(b"k" * 32), {BOOK}, {"plainwordidentifier"})
        self.assertEqual(clean(f"x-plainwordidentifier {BOOK}"), f"x-{OMITTED} {BOOK}")

    def test_an_unreadable_newer_result_is_reported(self):
        self.scan()
        (self.home / "inventory" / "inventory-99999999.json").write_text("{", encoding="utf-8")
        with redirect_stderr(StringIO()) as errors:
            self.assertIsNotNone(inventory_share._load(None))
        self.assertIn("inventory-99999999.json", errors.getvalue())

    def test_share_hides_credentials_and_omits_forbidden_files(self):
        self.scan()
        store = self.history()
        store.update(BANNED, {"structure": ("禁止", 0)})
        self.assertEqual(self.share("y", "y"), 0)
        (folder,) = self.shared()
        self.assertRegex(folder.name, r"^scan-\d{8}-")
        index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
        self.assertEqual({item["id"] for item in index["items"]}, {BOOK, FORM, STANDALONE, BOUND})
        path = "部門共有/下位/月次 Shift2026_Return_Forms"
        self.assertIn(path, {entry["path"] for entry in index["folder"]["folders"]})
        self.assertIn(path, {item["path"] for item in index["items"]})
        self.assertEqual(index["coverage"]["omittedByPolicy"], {"spreadsheets": 1, "forms": 0, "scripts": 1})
        text = "".join(path.read_text(encoding="utf-8") for path in folder.rglob("*") if path.is_file())
        for hidden in (TOKEN, BANNED, BANNED_GAS, "禁止された台帳"):
            self.assertNotIn(hidden, text)
        for kept in (EXTERNAL, "売上台帳", "担当者", "氏名", "担当メモ", "〈秘密〉"):
            self.assertIn(kept, text)
        self.assertIn("```mermaid", (folder / index["diagram"]).read_text(encoding="utf-8"))
        listed = {index["diagram"], "index.json"}
        for item in index["items"]:
            listed |= {
                entry[key]
                for entry in (item, *item.get("files", ()))
                for key in ("file", "headersFile")
                if key in entry
            }
        self.assertEqual(listed, {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()})
        with redirect_stdout(StringIO()):
            self.assertEqual(read_main(["show", str(folder / "sheets/0001.json")]), 0)
        self.assertEqual(store.mode(BOOK, "structure"), "許可")
        self.assertEqual(store.mode(BANNED, "structure"), "禁止")
        self.assertEqual({row[1] for row in store.history()}, {BOOK, "独立型スクリプト"})
        self.assertEqual(list((self.home / "inventory").glob("review-*")), [])

    def test_tabs_without_a_heading_are_listed_and_headings_of_an_older_scan_are_left_out(self):
        load = inventory_share._load_content

        def shared(change):
            def changed(name, kind, ident):
                data = load(name, kind, ident)
                if kind == "spreadsheet":
                    change(data["spreadsheets"][0])
                return data

            with patch.object(inventory_share, "_load_content", changed):
                self.assertEqual(self.share("y", "n"), 0)
            folder = max(self.shared(), key=lambda path: path.stat().st_mtime_ns)
            index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
            text = "".join(p.read_text(encoding="utf-8") for p in folder.rglob("*") if p.is_file())
            return next(item for item in index["items"] if item["id"] == BOOK), text

        self.scan()
        item, _ = shared(lambda book: None)
        self.assertIn("headersFile", item)
        self.assertNotIn("sheetsWithoutHeaders", item)
        item, text = shared(lambda book: book.pop("sheets_without_headers"))
        self.assertNotIn("headersFile", item)
        self.assertEqual(item["sheetsWithoutHeaders"], [0])
        self.assertNotIn("担当者", text)

    def test_a_forbidden_book_outside_the_folder_takes_its_script_and_shortcut_with_it(self):
        class Bound(Drive):
            def get_json(self, url, params):
                found = super().get_json(url, params)
                return found | {"parentId": EXTERNAL} if url.endswith(f"/projects/{STANDALONE}") else found

        self.scan(Bound(), "--script-id", STANDALONE)
        for number, (action, hidden) in enumerate(
            (("gas", (STANDALONE,)), ("structure", (STANDALONE, EXTERNAL, "別の場所"))), 1
        ):
            with self.subTest(action):
                self.history().update(EXTERNAL, {action: ("禁止", 0)})
                self.assertEqual(self.share("y", "n"), 0)
                folder = max(self.shared(), key=lambda path: path.stat().st_mtime_ns)
                self.assertEqual(len(self.shared()), number)
                text = "".join(path.read_text(encoding="utf-8") for path in folder.rglob("*") if path.is_file())
                self.assertEqual([word for word in hidden if word in text], [])
                self.assertIn(BOUND, text)

    def test_a_forbidden_form_is_left_out_before_the_review(self):
        self.scan()
        self.history().update(FORM, {"structure": ("禁止", 0)})
        self.assertEqual(self.share("y", "n"), 0)
        (folder,) = self.shared()
        index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["coverage"]["omittedByPolicy"]["forms"], 1)
        self.assertEqual(index["coverage"]["omittedByPolicy"]["spreadsheets"], 0)
        self.assertFalse((folder / "forms").exists())
        for path in folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(FORM, path.read_text(encoding="utf-8"))

    def test_nothing_is_shared_without_a_yes(self):
        self.scan()
        for answers in (("n",), ("",), (), ("y",)):
            with self.subTest(answers):
                self.assertEqual(self.share(*answers), 1)
                self.assertEqual(self.shared(), [])
        self.assertEqual(self.history().mode(BOOK, "structure"), "確認")
        self.assertEqual(list((self.home / "inventory").glob("review-*")), [])

    def test_interrupt_after_saving_keeps_receipt_without_sharing_unparsed_content(self):
        save = inventory.save_content

        def interrupt(text):
            save(text)
            raise KeyboardInterrupt

        with patch.object(inventory, "save_content", interrupt):
            result = inventory.collect_inventory(Drive(), [], folder=ROOT, executions=False, now=NOW)
        self.assertEqual(len(list(inventory.contents_dir().glob("*.json"))), 1)
        check = next(item for item in result["relationChecks"] if item["id"] == FORM)
        self.assertEqual((check["status"], check["received"], check["parsed"]), ("not_processed", True, False))
        self.assertTrue(result["source"]["contentFetched"])
        self.assertFalse(result["source"]["contentParsed"])
        self.assertEqual(result["summary"]["relation_received"], 1)
        self.assertNotIn("content", check)

    def test_mismatched_content_stops_before_review(self):
        data, _ = self.scan()
        checks = {item["id"]: item for item in data["relationChecks"]}
        self.history().update(BANNED, {"structure": ("禁止", 0)})
        path = next((self.home / "inventory").glob("inventory-*.json"))
        checks["other_form"] = {"content": inventory.save_content(json.dumps({"formId": "other"})).name}
        for ident, other in ((BOOK, BANNED), (BOUND, BANNED_GAS), (FORM, "other_form")):
            with self.subTest(ident=ident), patch.dict(checks[ident], content=checks[other]["content"]):
                path.write_text(json.dumps(data), encoding="utf-8")
                self.assertEqual(self.share("y", "y"), 1)
                self.assertEqual(self.shared(), [])
        original = json.loads(inventory.read_content(checks[BOOK]["content"]))
        original["spreadsheets"] *= 2
        checks[BOOK]["content"] = inventory.save_content(json.dumps(original)).name
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.share("y", "y"), 1)
        self.assertEqual(self.shared(), [])

    def during_publication(self, *, before=None, after=None, grant="y"):
        rename = os.rename

        def move(source, target, **options):
            if not Path(target).name.startswith("scan-"):
                return rename(source, target, **options)
            if before:
                before(Path(source))
            rename(source, target, **options)
            if after:
                after(Path(source))

        with patch.object(os, "rename", move):
            return self.share("y", grant)

    def test_interrupt_at_rename_without_confirmation_reports_uncertainty(self):
        self.scan()

        def interrupt(_source):
            raise KeyboardInterrupt

        self.assertEqual(self.during_publication(before=interrupt), 130)
        self.assertEqual(self.shared(), [])
        self.assertIn("結果は不明", self.err.getvalue())

    def test_interrupt_after_rename_reports_existing_share_without_grant(self):
        self.scan()

        def interrupt(_source):
            raise KeyboardInterrupt

        self.assertEqual(self.during_publication(after=interrupt), 130)
        (folder,) = self.shared()
        self.assertTrue((folder / "index.json").is_file())
        self.assertIn(str(folder), self.err.getvalue())
        self.assertIn("共有済み", self.err.getvalue())
        self.assertEqual(self.history().mode(BOOK, "structure"), "確認")

    def test_a_file_error_before_publication_is_reported_as_not_shared(self):
        self.scan()

        def refuse(_source):
            raise PermissionError

        self.assertEqual(self.during_publication(before=refuse), 1)
        self.assertEqual(self.shared(), [])
        self.assertEqual(list((self.home / "inventory").glob("publish-*")), [])
        self.assertEqual(self.history().mode(BOOK, "structure"), "確認")

    def test_replacement_at_final_move_never_receives_files(self):
        self.scan()
        original = self.project.with_name("original")

        def replace(_source):
            self.project.rename(original)
            projects.project(self.project.name, create=True)

        result = self.during_publication(before=replace)
        self.assertEqual(self.shared(), [])
        self.assertEqual(self.history().mode(BOOK, "structure"), "確認")
        if os.name == "nt":
            self.assertEqual(result, 1)
            self.assertFalse(original.exists())
        else:
            self.assertEqual(result, 3)
            self.assertEqual(len(list((original / "data").iterdir())), 1)

    def test_cleanup_preserves_replacements(self):
        self.scan()
        markers = []

        def replace(path):
            if path.exists():
                path.rename(self.home / ("moved-" + path.name))
            path.mkdir()
            markers.append(path / "keep")
            markers[-1].write_text("keep")

        def answers():
            (review,) = (self.home / "inventory").glob("review-*")
            replace(review)
            yield "n"

        self.assertEqual(self.share_with(answers()), 1)

        def refuse(path):
            replace(path)
            raise PermissionError

        self.assertEqual(self.during_publication(before=refuse), 3)
        self.assertEqual(self.shared(), [])
        self.assertEqual(self.during_publication(after=replace), 0)
        self.assertEqual(len(markers), 3)
        self.assertTrue(all(path.is_file() for path in markers))

    def test_replacement_at_recursive_delete_preserves_unrelated_files(self):
        folder = self.home / "inventory" / "review-replaced"
        folder.mkdir(parents=True)
        (folder / "private").touch()
        moved = folder.with_name("original")
        remove = shutil.rmtree
        attempts = []

        def replace_then_remove(path, **options):
            attempts.append(path)
            if os.name == "nt":
                with self.assertRaises(PermissionError):
                    folder.rename(moved)
            else:
                folder.rename(moved)
                folder.mkdir()
                (folder / "keep").touch()
            remove(path, **options)

        with patch.object(shutil, "rmtree", replace_then_remove), redirect_stderr(self.err):
            inventory_share._remove_private(folder, folder.lstat())
        self.assertTrue(attempts)
        if os.name == "nt":
            self.assertFalse(folder.exists())
        else:
            self.assertTrue((folder / "keep").is_file())
            self.assertFalse((moved / "private").exists())

    def test_a_file_in_use_does_not_keep_the_rest_of_the_review_copy(self):
        self.scan()
        opened = []

        def answers():
            (review,) = (self.home / "inventory").glob("review-*")
            opened.append(next(path for path in review.rglob("*") if path.is_file()).open("rb"))
            self.addCleanup(opened[0].close)
            yield "n"

        self.assertEqual(self.share_with(answers()), 1)
        left = [path for path in (self.home / "inventory").glob("review-*/**/*") if path.is_file()]
        self.assertLessEqual(len(left), 1)
        self.assertEqual("非公開の作業フォルダ" in self.err.getvalue(), bool(left))

    def test_a_file_error_after_publication_names_the_shared_folder(self):
        self.scan()
        with patch.object(access.Store, "log", side_effect=OSError):
            self.assertEqual(self.share("y", "y"), 3)
        (folder,) = self.shared()
        self.assertIn(str(folder), self.err.getvalue())

    def test_moving_the_shared_folder_does_not_undo_the_publication(self):
        self.scan()

        def move(*_args, **_options):
            (folder,) = self.shared()
            folder.rename(folder.with_name("moved"))
            raise OSError

        with patch.object(access.Store, "log", move):
            self.assertEqual(self.share("y", "n"), 3)
        self.assertEqual([path.name for path in self.shared()], ["moved"])
        self.assertIn("共有済み", self.err.getvalue())

    def test_a_replaced_project_does_not_receive_the_share(self):
        self.scan()
        original = self.project.with_name("original")

        def answers():
            self.project.rename(original)
            projects.project(self.project.name, create=True)
            yield "y"
            yield "y"

        self.assertEqual(self.share_with(answers()), 1)
        self.assertEqual(self.shared(), [])
        self.assertEqual(list((original / "data").iterdir()), [])
        self.assertEqual(self.history().mode(BOOK, "structure"), "確認")

    def test_existing_private_folders_are_never_removed(self):
        self.scan()
        kept = [self.home / "inventory" / f"{kind}-fixed" / "keep.txt" for kind in ("review", "publish")]
        for path in kept:
            path.parent.mkdir()
            path.write_text("keep", encoding="utf-8")
        with patch.object(projects, "timestamp", return_value="fixed"):
            self.assertEqual(self.share("y", "n"), 0)
        self.assertTrue(all(path.is_file() for path in kept))

    def test_interrupt_during_history_does_not_deny_publication(self):
        self.scan()
        with patch.object(access.Store, "log", side_effect=KeyboardInterrupt):
            self.assertEqual(self.share("y", "n"), 130)
        (folder,) = self.shared()
        self.assertIn(str(folder), self.err.getvalue())
        self.assertIn("共有済み", self.err.getvalue())

    def manager(self):
        """管理画面に当たる，共有処理とは別の接続．"""
        store = self.history()
        store.db.execute("PRAGMA busy_timeout=0")
        return store

    def test_a_ban_while_files_are_prepared_stops_the_share(self):
        self.scan()
        manager, write = self.manager(), inventory_share._write_files

        def ban(folder, files):
            manager.update(BOOK, {"structure": ("禁止", 0)})
            write(folder, files)
            self.assertTrue(folder.is_relative_to(self.home))
            self.assertEqual(self.shared(), [])

        with patch.object(inventory_share, "_write_files", ban):
            self.assertEqual(self.share("y", "y"), 1)
        self.assertEqual(self.shared(), [])
        self.assertEqual(manager.mode(BOOK, "structure"), "禁止")

    def test_a_ban_cannot_come_between_the_final_check_and_the_share(self):
        self.scan()
        manager = self.manager()
        attempts = []

        def ban(source):
            self.assertTrue(source.is_relative_to(self.home))
            with self.assertRaises(sqlite3.OperationalError) as error:
                manager.update(BOOK, {"structure": ("禁止", 0)})
            attempts.append(error.exception.sqlite_errorcode)

        self.assertEqual(self.during_publication(before=ban, grant="n"), 0)
        self.assertEqual(attempts, [sqlite3.SQLITE_BUSY])
        self.assertEqual(len(self.shared()), 1)
        self.assertEqual(manager.mode(BOOK, "structure"), "確認")

    def test_a_ban_after_the_share_is_not_replaced_by_the_grant(self):
        self.scan()
        manager, log = self.manager(), access.Store.log

        def ban(store, *args, **options):
            if manager.mode(BOOK, "structure") != "禁止":
                manager.update(BOOK, {"structure": ("禁止", 0)})
            return log(store, *args, **options)

        with patch.object(access.Store, "log", ban):
            self.assertEqual(self.share("y", "y"), 0)
        self.assertEqual(len(self.shared()), 1)
        self.assertEqual(manager.mode(BOOK, "structure"), "禁止")
        self.assertEqual(manager.mode(BANNED, "structure"), "許可")
        self.assertIn("売上台帳", self.err.getvalue())

    def test_a_folder_scan_refuses_targets_that_could_lie_outside(self):
        for option in ("--form-id", "--sheet-id", "--gas-id"):
            with self.subTest(option):
                transport = Drive()
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    code = inventory.main(
                        ["--folder", ROOT, option, OUTSIDE],
                        credentials_loader=lambda *_a, **_k: object(),
                        transport_factory=lambda _credentials: transport,
                        now=NOW,
                    )
                self.assertEqual((code, transport.calls), (1, []))
        with self.assertRaises(ValueError):
            inventory.collect_inventory(Drive(), [], gas_ids=[OUTSIDE], now=NOW, folder=ROOT)

    def test_a_script_with_an_unknown_parent_is_not_read(self):
        class Unverified(Drive):
            def get_json(self, url, params):
                if url.endswith(f"/projects/{OUTSIDE}"):
                    raise inventory.InventoryError("synthetic", 503)
                return super().get_json(url, params)

        transport = Unverified()
        result = inventory.collect_inventory(transport, [OUTSIDE, BOUND], executions=False, now=NOW, folder=ROOT)
        self.assertEqual(result["summary"]["script_projects_failed"], 1)
        read = [url for url, _ in transport.calls if url.endswith("/content")]
        self.assertEqual([url.split("/")[-2] for url in read], [BOUND, STANDALONE])


class FolderInputTest(unittest.TestCase):
    def test_folder_id_cannot_change_the_drive_query(self):
        self.assertEqual(inventory.parse_folder(f" {ROOT} "), ROOT)
        for value in ("a' or 'b", "a/b", "", str(Path("x") / "y")):
            with self.subTest(value), self.assertRaises(ValueError):
                inventory.parse_folder(value)

    def test_a_file_is_not_accepted_as_a_folder(self):
        class File:
            def get_json(self, url, _params):
                return {"id": BOOK, "name": "台帳", "mimeType": inventory.SPREADSHEET_MIME}

        with self.assertRaises(inventory.InventoryError):
            inventory.enumerate_folder(File(), BOOK)


if __name__ == "__main__":
    unittest.main()
