"""Synthetic final diff, independent of publication or a source directory."""
from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import unittest
from unittest.mock import Mock

from spsheet_write import gas


class CandidateViewTest(unittest.TestCase):
    def setUp(self):
        self.old = {"合成.gs": b"\xef\xbb\xbflet x=1;\r\n"}
        body = "".join(f"const item{i} = {i};\r\n" for i in range(250))
        self.model = gas.GasReviewVM("a" * 64, (0, 1), (("合成.gs", b"\xef\xbb\xbf" + body.encode()),))
        self.lines = tuple(self.model.lines(self.old))

    def test_new_file_cannot_alias_an_unshared_source(self):
        plan = Mock(edits=[{"file": "code.gs", "new": "x();"}])
        with self.assertRaisesRegex(gas.ReviewError, "衝突"):
            gas.locate(plan, {}, {"Code.gs"})

    def test_project_registration_and_source_identity(self):
        from contextlib import chdir
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from spsheet_core import access, projects
        from spsheet_get import gas as share

        with TemporaryDirectory() as temp, patch.object(access, "home", return_value=Path(temp) / "private"):
            roots = []
            for repo in ("one", "two"):
                path = Path(temp) / repo
                path.mkdir()
                with chdir(path):
                    project = projects.project("same", create=True)
                    source = share.ensure_folder(project)
                    self.assertEqual(source, share.ensure_folder(project))
                    roots.append(source)
                    (source / "gas" / "mixed.gs").write_bytes(b"a();\r\nb();\r")
                    (source / "gas" / "mixed2.gs").write_bytes(b"a();\r\nb();\n")
                    files, skipped, raw = share.read_sources(source)
                    self.assertFalse(files or raw)
                    self.assertEqual(len(skipped), 2)
                    self.assertTrue(all("改行" in reason for _, reason in skipped))
            self.assertNotEqual(*roots)

    def test_pending_publication_blocks_followup_and_digest_swap(self):
        from contextlib import chdir
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from spsheet_core import access, projects
        from spsheet_get import cell_exports as registry

        with TemporaryDirectory() as temp, chdir(temp), patch.object(access, "home", return_value=Path(temp) / "private"):
            project = projects.project("demo", create=True)
            base = project / "sources" / "script" / "releases"
            def issue(key, digest="a", state="READY", **kw):
                registry.gas_release(project, "script", key, base / key, digest, state, **kw)

            self.assertIsNone(registry.active_gas_release(project, "script"))
            issue("rel-a")
            (base / "rel-a").mkdir(parents=True)
            with self.assertRaises(ValueError):
                issue("rel-b")
            with self.assertRaises(ValueError):
                issue("rel-a", "different", "VISIBLE_UNCONFIRMED", expected="READY")
            issue("rel-a", "a", "VISIBLE_UNCONFIRMED", expected="READY")
            with self.assertRaises(ValueError):
                issue("rel-c")
            self.assertIsNone(registry.active_gas_release(project, "script"))

    def test_proposal_normalizes_crlf_and_rejects_bare_cr(self):
        draft = {"file": "New.gs", "new": "f();\r\n"}
        plan = gas.GasPlan(gas.STANDALONE, "test", [draft])
        self.assertEqual(plan.edits[0]["new"], "f();\n")
        self.assertEqual(draft["new"], "f();\r\n")
        with self.assertRaises(gas.ReviewError):
            gas.GasPlan(gas.STANDALONE, "test", [dict(draft, new="f();\r")])

    def test_candidate_is_immutable_and_preserves_endings(self):
        self.assertIn("BOMあり　CRLF　末尾改行あり", self.lines[1])
        self.assertIn("末尾改行なし", gas.encoding_label(b"x"))
        self.assertIn("+const item249 = 249;", self.lines)
        with self.assertRaises(FrozenInstanceError):
            self.model.files = ()
        change = object.__new__(gas.Change)
        change.current = Mock()
        change.composed = None
        with self.assertRaises(gas.ReviewError):
            change.export_candidate(self.model)

    def test_non_lf_changes_are_not_swallowed_by_diff(self):
        # JS treats U+2028 as a line break but form feed as whitespace.
        model = gas.GasReviewVM("b" * 64, (0,), (("a.gs", b"return\f1;\n"),))
        lines = tuple(model.lines({"a.gs": "return\u20281;\n".encode()}))
        self.assertIn("-return\u20281;", lines)
        self.assertIn("+return\f1;", lines)

    @unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
    def test_native_final_page(self):
        import tkinter as tk
        from tkinter import ttk
        from spsheet_core import review_style as ui
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display")
        self.addCleanup(root.destroy)
        root.title("spsheet-test-gas-final")
        root.geometry("900x560")
        ui.configure(root)
        ttk.Label(root, text="2 件の選択，1 ファイル．この内容を非公開候補に出力します．").pack(anchor="w", padx=12, pady=10)
        footer = ttk.Frame(root, padding=12)
        footer.pack(side="bottom", fill="x")
        ttk.Button(footer, text="戻る").pack(side="left")
        ttk.Button(footer, text="この差分を候補に出力", style="Primary.TButton").pack(side="right")
        gas.diff_view(root, self.lines, ui)
        root.update()
        controls = [w for frame in root.winfo_children() for w in frame.winfo_children()]
        preview = next(w for w in controls if isinstance(w, tk.Text))
        self.assertIn("BOMあり", preview.get("1.0", "end"))
        self.assertNotIn("item249", preview.get("1.0", "end"))
        if __name__ == "__main__" and os.name == "nt":
            from tk_screenshot import capture_tk_window
            capture_tk_window(root, "gas-final.png")
        button = next(w for w in controls if isinstance(w, ttk.Button) and w.cget("text") == "次へ")
        button.invoke()
        self.assertIn("item110", preview.get("1.0", "end"))
        entry = next(w for w in controls if isinstance(w, ttk.Entry))
        entry.insert(0, "item249")
        entry.event_generate("<Return>")
        root.after(240, root.quit)
        root.mainloop()
        self.assertIn("item249", preview.get("1.0", "end"))
        self.assertNotIn("item110", preview.get("1.0", "end"))
        self.assertTrue(button.instate(["disabled"]))


if __name__ == "__main__":
    unittest.main()
