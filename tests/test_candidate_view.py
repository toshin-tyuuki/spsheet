"""Synthetic final diff, independent of publication or a source directory."""
from dataclasses import FrozenInstanceError
from pathlib import Path
import unittest
from unittest.mock import Mock

from spsheet_write import gas


class CandidateViewTest(unittest.TestCase):
    def setUp(self):
        body = "".join(f"const item{i} = {i};\r\n" for i in range(250))
        self.model = gas.GasReviewVM("a" * 64, (0, 1), (("合成.gs", b"\xef\xbb\xbf" + body.encode()),))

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
        self.assertEqual(gas.encoding_label(self.model.files[0][1]), "UTF-8 BOMあり　CRLF　末尾改行あり")
        self.assertIn("末尾改行なし", gas.encoding_label(b"x"))
        with self.assertRaises(FrozenInstanceError):
            self.model.files = ()
        change = object.__new__(gas.Change)
        change.current = Mock()
        change.composed = None
        with self.assertRaises(gas.ReviewError):
            change.export_candidate(self.model, "a" * 32, "b" * 64, on_placed=self.fail)

    def test_non_lf_changes_are_not_swallowed_by_diff(self):
        # JS treats U+2028 as a line break but form feed as whitespace. The per-edit preview splits
        # only on CR/LF, so neither change can disappear from the diff the person reviews.
        self.assertEqual(gas._source_lines("return\u20281;\r\n"), ["return\u20281;"])
        self.assertEqual(gas._source_lines("return\f1;\n"), ["return\f1;"])

if __name__ == "__main__":
    unittest.main()
