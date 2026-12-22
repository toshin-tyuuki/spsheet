import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from offline import OfflineProject
from tk_support import run_with_driver, tk_root


class GuiTestOptIn(unittest.TestCase):
    def setUp(self):
        self.tk = SimpleNamespace(Tk=Mock())
        self.enterContext(patch.dict(sys.modules, {"tkinter": self.tk}))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_default_does_not_create_a_window(self):
        action = Mock()
        with self.assertRaises(unittest.SkipTest):
            tk_root()
        with self.assertRaises(unittest.SkipTest):
            run_with_driver(Mock(), action)
        self.tk.Tk.assert_not_called()
        action.assert_not_called()

    def test_gui_and_capture_each_opt_in(self):
        for flag in ("SPSHEET_RUN_GUI_TESTS", "SPSHEET_CAPTURE_TK"):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "1"}):
                self.assertIs(tk_root(), self.tk.Tk.return_value)
        self.assertEqual(self.tk.Tk.call_count, 2)


class ResultLeakCheck(OfflineProject):
    def test_a_path_escaped_in_json_is_still_found(self):
        ref = "R-" + "0" * 32
        answer = {"status": "ok", "request_ref": ref, "phase": "terminal", "retryability": "never_same_attempt"}
        print(json.dumps(answer | {"files": [str(self.folder / "x")]}))
        print(ref, file=sys.stderr)
        with self.assertRaises(AssertionError):
            self.result("ok")
