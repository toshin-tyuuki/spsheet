"""Each sample screen is prepared from synthetic data without opening a window."""

import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

import as_person  # noqa: F401

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sample_ui.py"
spec = importlib.util.spec_from_file_location("sample_ui", SCRIPT)
sample_ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sample_ui)

# The call that shows each screen. autospec also checks the arguments the script passes.
ENTRIES = {
    "cells": "spsheet_get.review_cells.CellReview",
    "structure": "spsheet_get.execution._choose_structure_disclosure",
    "gas": "spsheet_get.gas.GasReview",
    "write": "spsheet_write.cli.execute_local",
    "manage": "spsheet_auto.cli.dashboard",
}


class SampleScreenTest(unittest.TestCase):
    def test_every_screen_reaches_its_window(self):
        self.assertEqual(set(ENTRIES), set(sample_ui.SCREENS))
        for screen, entry in ENTRIES.items():
            with self.subTest(screen=screen), patch("tkinter.Tk"), patch(entry, autospec=True) as shown:
                sample_ui.run(screen)
                shown.assert_called_once()


if __name__ == "__main__":
    unittest.main()
