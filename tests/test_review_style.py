"""Headless unit tests for the shared Tk helpers in spsheet_core.review_style.

Widgets are fakes that record calls; no Tk root is created. Only the
decision logic of each helper (call order, cancellation, Escape guarding,
column normalisation) is asserted, never layout or widget appearance.
"""

import tkinter as tk
import unittest

from spsheet_core import review_style as ui


class FakeWidget:
    def __init__(self, *, fail_cancel=False, fail_clear=False, fail_append=False):
        self.calls = []
        self.fail_cancel = fail_cancel
        self.fail_clear = fail_clear
        self.fail_append = fail_append

    def after_cancel(self, timer_id):
        self.calls.append(("after_cancel", timer_id))
        if self.fail_cancel:
            raise tk.TclError("destroyed")

    def after(self, delay_ms, callback):
        self.calls.append(("after", delay_ms, callback))
        return "new-id"

    def after_idle(self, callback):
        self.calls.append(("after_idle", callback))
        return "idle-id"

    def clipboard_clear(self):
        self.calls.append(("clipboard_clear",))
        if self.fail_clear:
            raise tk.TclError("destroyed")

    def clipboard_append(self, text):
        self.calls.append(("clipboard_append", text))
        if self.fail_append:
            raise tk.TclError("destroyed")


class CopyTextTest(unittest.TestCase):
    def test_clear_failure_skips_append(self):
        widget = FakeWidget(fail_clear=True)
        self.assertFalse(ui.copy_text(widget, "text"))
        self.assertEqual(widget.calls, [("clipboard_clear",)])

    def test_append_failure_returns_false(self):
        widget = FakeWidget(fail_append=True)
        self.assertFalse(ui.copy_text(widget, "text"))


class FakeDialog:
    def __init__(self, grab_owner=None):
        self.calls = []
        self.grab_owner = grab_owner

    def bind(self, sequence, handler):
        self.calls.append(("bind", sequence, handler))
        self.handler = handler

    def grab_set(self):
        self.calls.append(("grab_set",))

    def focus_set(self):
        self.calls.append(("focus_set",))

    def focus_force(self):
        self.calls.append(("focus_force",))

    def grab_current(self):
        return self.grab_owner

    def winfo_children(self):
        return []

    def winfo_class(self):
        return "Toplevel"

    def winfo_exists(self):
        return True


class ActivateModalTest(unittest.TestCase):
    def test_guarded_escape_yields_to_modal_child(self):
        dialog = FakeDialog(grab_owner=object())
        seen = []
        ui.activate_modal(dialog, on_escape=lambda _e: seen.append(True), guard_modal_child=True)
        dialog.handler("event")
        self.assertEqual(seen, [])

    def test_guarded_escape_runs_without_modal_child(self):
        dialog = FakeDialog(grab_owner=None)
        seen = []
        ui.activate_modal(dialog, on_escape=lambda _e: seen.append(True), guard_modal_child=True)
        dialog.handler("event")
        self.assertEqual(seen, [True])


class ContrastAndThemeGuiTest(unittest.TestCase):
    @staticmethod
    def _contrast(fg, bg):
        def lum(hex_color):
            channels = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
            lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        high, low = sorted((lum(fg), lum(bg)), reverse=True)
        return (high + 0.05) / (low + 0.05)

    def test_disabled_button_contrast_meets_aa(self):
        self.assertGreaterEqual(self._contrast(ui.DISABLED_FG, ui.DISABLED_BG), 4.5)

    def test_tooltip_is_modeless_and_does_not_block_escape(self):
        from tkinter import font as tkfont
        from tkinter import ttk

        from spsheet_core import task_shell
        from tk_support import pump, tk_root

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        ui.configure(root)
        button = ttk.Button(root, text="確認")
        button.pack(padx=12, pady=12)
        ui.tooltip(button, "説明テキスト", delay_ms=1)
        escaped = []
        root.bind("<Escape>", lambda _e: None if task_shell.modal_child_open(root) else escaped.append(True))

        root.deiconify()
        root.wait_visibility()
        button.focus_force()
        pump(root, 2)
        button.event_generate("<FocusIn>")
        tips = []
        import time

        deadline = time.monotonic() + 0.5
        while not tips and time.monotonic() < deadline:
            pump(root, 1)
            time.sleep(0.01)
            tips = [w for w in button.winfo_children() if w.winfo_class() == "Toplevel"]
        self.assertEqual(len(tips), 1)
        self.assertTrue(getattr(tips[0], "_spsheet_modeless", False))
        self.assertFalse(task_shell.modal_child_open(root))
        label = tips[0].winfo_children()[0]
        self.assertEqual(tkfont.nametofont(str(label.cget("font")), root).actual("size"), 9)

        button.focus_force()
        pump(root, 2)
        button.event_generate("<Escape>")
        pump(root, 2)
        self.assertEqual(escaped, [True])
        self.assertFalse([w for w in button.winfo_children() if w.winfo_class() == "Toplevel"])


if __name__ == "__main__":
    unittest.main()
