"""相関図の合成試験．Googleへは接続しない．"""

import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

import as_person  # noqa: F401
from spsheet_auto import inventory_diagram, inventory_results
from test_inventory_results import linked_data, private_dir, save


def edge(source, relation, dest, resolved=True, kind="spreadsheet"):
    return {
        "fromKind": kind,
        "fromId": source,
        "relation": relation,
        "toKind": "spreadsheet",
        "toId": dest,
        "resolved": resolved,
    }


def arrows(text):
    """図の線を {(元のID, 線, 先のID)} で返す．IDは表の記号から引く．表にない点はNoneにする．"""
    ids = dict(re.findall(r"^\| (n\d+) \|.*\| `([^`]+)` \|$", text, re.M))
    found = re.findall(r"^  (n\d+) (\S+?)\|.*\| (n\d+)$", text, re.M)
    return {(ids.get(source), line, ids.get(dest)) for source, line, dest in found}


class InventoryDiagramTest(unittest.TestCase):
    def test_arrows_follow_the_data_and_keep_unknowns_visible(self):
        text = inventory_diagram.markdown(
            {name: ("spreadsheet", name, "場所") for name in ("a", "b", "c", "alone")},
            [
                edge("a", "IMPORTRANGE", "b"),
                edge("form", "responsesTo", "a", kind="form"),
                edge("gas", "boundTo", "a", kind="script"),
                edge("gas", "writeCandidate", "b", kind="script"),
                edge("gas", "openById", "b", kind="script"),
                edge("gas", "openById", "c", kind="script"),
                edge("b", "IMPORTRANGE", None, resolved=False),
                edge("a", "chart", "a"),
            ],
        )
        self.assertEqual(
            arrows(text),
            {
                ("b", "-->", "a"),
                ("form", "-->", "a"),
                ("gas", "---", "a"),
                ("gas", "-->", "b"),
                ("gas", "--o", "c"),
                (None, "-.->", "b"),
            },
        )
        self.assertIn("見つからなかったファイル 1件", text)

    def test_unrelated_unknowns_do_not_join_files(self):
        text = inventory_diagram.markdown({}, [edge(name, "IMPORTRANGE", None, resolved=False) for name in "ab"])
        self.assertEqual(text.count("```mermaid"), 2)

    def test_names_cannot_change_the_diagram_or_the_page(self):
        hostile = '1. "]\n```\n%%{init: {}}%% <img src=x> ![x](https://example.com/x) | `x` #quot; end'
        text = inventory_diagram.markdown(
            {"a": ("spreadsheet", hostile, hostile), "b": ("form", hostile, None)}, [edge("a", "IMPORTRANGE", "b")]
        )
        (chart,) = re.findall(r"^```mermaid\n(.*?)^```$", text, re.M | re.S)
        self.assertEqual(text.count("\n```"), 2)
        for label in re.findall(r'"(.*)"', chart):
            self.assertNotRegex(re.sub(r"#\d+;", "", label), r'["#<>&%{}\\`]|^\d+\.')
        self.assertEqual(arrows(text), {("b", "-->", "a")})
        for row in re.findall(r"^\| n\d+ .*$", text, re.M):
            self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), 6)
            self.assertNotRegex(row, r"(?<!\\)[<\[]")

    def test_masks_remove_every_name_or_id(self):
        files = {"id-aaaaaa": ("spreadsheet", "台帳", "人事/採用"), "id-bbbbbb": ("form", "申込", "人事")}
        relations = [edge("id-bbbbbb", "responsesTo", "id-aaaaaa", kind="form"), edge("id-aaaaaa", "openById", "id-cc")]
        names, ids = ("台帳", "申込", "人事", "採用"), ("id-aa", "id-bb", "id-cc")
        for masks, hidden, kept in (
            ({"mask_names": True}, names, ids),
            ({"mask_ids": True}, ids, names),
            ({"mask_names": True, "mask_ids": True}, names + ids, ()),
        ):
            with self.subTest(masks):
                text = inventory_diagram.markdown(files, relations, **masks)
                self.assertIn("-->", text)
                self.assertEqual([word for word in hidden if word in text], [])
                self.assertEqual([word for word in kept if word not in text], [])

    def test_command_draws_only_the_traced_range_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as folder, private_dir(folder):
            save(folder, "inventory-20261219T010203Z.json", linked_data())
            path = Path(folder) / "diagram.md"

            def run(*argv):
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    return inventory_results.main([*argv, "--diagram", str(path)])

            self.assertEqual(run("--trace", "sheet-a", "--depth", "1"), 0)
            traced = path.read_text(encoding="utf-8")
            self.assertIn("script-bound", traced)
            self.assertNotIn("form-responses", traced)
            self.assertEqual(run(), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), traced)
            path.unlink()
            self.assertEqual(run("--search", "x"), 1)
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                self.assertEqual(inventory_results.main(["--mask-names"]), 1)
            self.assertFalse(path.exists())
            self.assertEqual(run(), 0)
            self.assertIn("form-responses", path.read_text(encoding="utf-8"))
            path.unlink()
            self.assertEqual(run("--mask-names", "--mask-ids"), 0)
            masked = path.read_text(encoding="utf-8")
            for hidden in ("Alpha sheet", "Responses form", "sheet-a", "form-responses", "script-bound"):
                self.assertNotIn(hidden, masked)


if __name__ == "__main__":
    unittest.main()
