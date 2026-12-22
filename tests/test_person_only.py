"""Commands only a person may run stop themselves in an AI session, even when the hook did not see them."""

import io
import os
import runpy
import unittest
from contextlib import redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_auto import cli as auto
from spsheet_auto import inventory, inventory_results, inventory_share
from spsheet_core import AGENT_VARIABLES, require_person
from spsheet_get import cli as read
from spsheet_get import review_cells, structure
from spsheet_write import cli as write

SID = "synthetic-ledger-0123456789"
MIGRATE = Path(__file__).resolve().parents[1] / "scripts/migrate_history.py"


class PersonOnlyTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, dict.fromkeys(AGENT_VARIABLES, "")))
        os.environ["CLAUDECODE"] = "1"
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def test_every_person_only_entry_stops_in_an_ai_session(self):
        for name, run in {
            "structure": lambda: read.main(["structure", SID]),
            "review-cells": lambda: read.main(["review-cells"]),
            "structure module": lambda: structure.run([SID]),
            "review-cells module": lambda: review_cells.main([]),
            "review": lambda: write.main(["review", "missing.json"]),
            "apply": lambda: write.main(["apply"]),
            "retry": lambda: write.main(["retry", "missing.json"]),
            "manage": lambda: auto.main(["manage"]),
            "start": lambda: auto.main(["start"]),
            "inventory": lambda: auto.main(["inventory"]),
            "inventory module": lambda: inventory.main([]),
            "inventory-results": lambda: auto.main(["inventory-results"]),
            "inventory-results module": lambda: inventory_results.main([]),
            "inventory-share": lambda: inventory_share.run(None),
            "Google sign-in": lambda: inventory.load_user_credentials("credentials.json", "token.json"),
            "saved inventory": lambda: inventory_results.load_result("missing.json"),
            "migration": lambda: runpy.run_path(str(MIGRATE), run_name="__main__"),
        }.items():
            with self.subTest(name), self.assertRaisesRegex(SystemExit, "人だけが実行できます"):
                run()

    def test_help_and_the_ai_entries_are_not_stopped(self):
        for main, argv in [
            (read.main, ["structure", "--help"]),
            (read.main, ["review-cells", "--help"]),
            (write.main, ["apply", "--help"]),
            (auto.main, ["manage", "--help"]),
            (auto.main, ["inventory", "--help"]),
        ]:
            with self.subTest(argv):
                try:
                    code = main(argv)
                except SystemExit as exc:
                    code = exc.code
                self.assertEqual(code, 0)
        stop = Mock()
        for module in (write, structure, review_cells):
            self.enterContext(patch.object(module, "require_person", stop))
        for main, argv in [(read.main, ["request", "structure"]), (write.main, ["plan"])]:
            with self.subTest(argv), suppress(SystemExit):  # the arguments are missing
                main(argv)
        stop.assert_not_called()

    def test_a_person_is_not_stopped(self):
        with patch.dict(os.environ, {"CLAUDECODE": ""}):
            require_person()


if __name__ == "__main__":
    unittest.main()
