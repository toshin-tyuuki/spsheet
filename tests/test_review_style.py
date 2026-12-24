"""Headless unit tests for the shared Tk helpers in spsheet_core.review_style.

Widgets are fakes that record calls; no Tk root is created. Only the
decision logic of each helper (call order, cancellation, Escape guarding,
column normalisation) is asserted, never layout or widget appearance.
"""

import threading
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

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


class ShortcutTest(unittest.TestCase):
    def test_native_redo_and_compatibility_keys(self):
        for system, native, label in (
            ("x11", "<Control-Key-Z>", "Ctrl+Shift+Z"),
            ("wayland", "<Control-Key-Z>", "Ctrl+Shift+Z"),
            ("win32", "<Control-Key-y>", "Ctrl+Y"),
            ("aqua", "<Shift-Command-Key-z>", "⌘+Shift+Z"),
        ):
            widget = Mock()
            widget.tk.call.return_value = system
            widget.event_info.return_value = (native,)
            redo = ui.bind_shortcut(widget, "redo", lambda e: None)
            self.assertIn("<<Redo>>", redo)
            self.assertEqual("<Control-y>" in redo, system != "win32")
            self.assertNotIn("<Control-Shift-Z>", redo)
            self.assertTrue(ui.shortcut_pressed(widget, Mock(state=4)))
            self.assertEqual(ui.shortcut_pressed(widget, Mock(state=8)), system == "aqua")
            self.assertEqual(ui.shortcut_label(widget, "{redo}"), label)

    def test_a_new_screen_finalizes_earlier_ones_on_the_main_thread(self):
        finalized = []

        class Screen:
            def __init__(self):
                self.me = self  # a cycle, as Tk widgets form, which only the collector frees

            def __del__(self):
                finalized.append(threading.current_thread())

        Screen()
        with patch.object(tk, "Tk"):
            ui.new_root()
        self.assertEqual(finalized, [threading.main_thread()])

    def test_tk_dispatches_shortcuts(self):
        from tk_support import pump, tk_root, wait_until

        root = tk_root()
        self.addCleanup(root.destroy)
        canvas = tk.Canvas(root)
        canvas.pack()
        pump(root)
        canvas.focus_force()
        wait_until(root, lambda: root.focus_get() == canvas)
        calls = []
        for action in ("undo", "redo", "find", "confirm", "approve"):
            ui.bind_shortcut(root, action, lambda e, action=action: calls.append(action))
        for action in ("select_all", "approve", "toggle"):
            ui.bind_shortcut(canvas, action, lambda e, action=action: calls.append(action) or "break")
        for modifier in ("Control", "Command") if ui.aqua(root) else ("Control",):
            calls.clear()
            redo = "Shift-Z" if modifier == "Command" else "y"
            for key in ("z", redo, "f", "Return", "a", "Shift-A"):
                canvas.event_generate(f"<{modifier}-{key}>")
            self.assertEqual(calls, ["undo", "redo", "find", "confirm", "select_all", "approve"])
            calls.clear()
            # Tk swaps the case for Lock itself, so these arrive as F, a and A.
            for key in (f"{modifier}-Lock-f", f"{modifier}-Shift-Lock-A", "Alt-Lock-a"):
                canvas.event_generate(f"<{key}>")
            self.assertEqual(calls, ["find", "approve", "approve"])
            calls.clear()
            canvas.event_generate(f"<{modifier}-Button-1>")
            self.assertEqual(calls, [] if ui.aqua(root) and modifier == "Control" else ["toggle"])
        calls.clear()
        for action in ("Undo", "Redo", "SelectAll"):
            canvas.event_generate(f"<<{action}>>")
        self.assertEqual(calls, ["undo", "redo", "select_all"])
        if root.tk.call("tk", "windowingsystem") == "x11":
            calls.clear()
            canvas.event_generate("<Control-Shift-Z>")
            canvas.event_generate("<Control-Shift-F>")
            self.assertEqual(calls, ["redo"])

    def test_touchpad_scrolls_both_axes_by_distance(self):
        from tk_support import pump, tk_root, wait_until

        root = tk_root()
        self.addCleanup(root.destroy)
        if tk.TkVersion < 9:
            self.skipTest("TouchpadScroll needs Tk 9")
        pump(root)
        root.focus_force()
        wait_until(root, lambda: root.focus_get() == root)
        steps = []
        ui.bind_wheel(
            root, lambda e: steps.append(("y", ui.wheel_step(e))), lambda e: steps.append(("x", ui.wheel_step(e)))
        )
        half = ui.TOUCHPAD_STEP // 2
        for dx, dy in ((0, -half), (0, -half), (half * 2, 0), (0, half * 4)):
            root.event_generate("<TouchpadScroll>", delta=(dx << 16) | (dy & 0xFFFF))
        self.assertEqual(steps, [("y", 1), ("x", -1), ("y", -1), ("y", -1)])

    def test_mac_quit_uses_the_window_close_handler(self):
        from tk_support import tk_root

        root = tk_root()
        self.addCleanup(root.destroy)
        root.tk.eval("namespace eval ::tk::mac {}")
        with patch.object(ui, "aqua", return_value=True):
            ui.configure(root)
        closed = []
        root.protocol("WM_DELETE_WINDOW", lambda: closed.append(True))
        root.tk.eval("::tk::mac::Quit")
        self.assertEqual(closed, [True])
        self.assertTrue(root.winfo_exists())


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


class LayoutScaleTest(unittest.TestCase):
    """Window sizes follow the size fonts are really drawn at, which tk scaling does not report."""

    def scale(self, kanji_width):
        root = Mock()
        root.nametowidget.return_value = root
        with patch.object(ui, "font_family", return_value="any"), patch.object(ui.tkfont, "Font") as font:
            font.return_value.measure.return_value = kanji_width
            return ui.layout_scale(root), ui.px(root, 720), ui.px(root, 0)

    def test_scale_follows_the_drawn_font_and_never_shrinks(self):
        self.assertEqual(self.scale(96), (1, 720, 0))
        self.assertEqual(self.scale(99), (1, 720, 0))  # rounding of a 96 dpi font
        self.assertEqual(self.scale(72), (1, 720, 0))  # macOS draws a point as one pixel
        self.assertEqual(self.scale(144), (1.5, 1080, 0))

    def test_window_sizes_scale_once_and_stay_on_screen(self):
        window = Mock()
        window.winfo_screenwidth.return_value, window.winfo_screenheight.return_value = 1624, 1080
        with patch.object(ui, "layout_scale", return_value=1.5):
            ui.fit_window(window, 720, 400, min_width=540, min_height=300)
            window.geometry.assert_called_with("1080x600")
            window.minsize.assert_called_with(810, 450)
            ui.fit_window(window, 720, 400, measured=True)
            window.geometry.assert_called_with("720x400")
            ui.fit_window(window, 1280, 820, min_width=1200, min_height=800)
            window.geometry.assert_called_with("1600x1000")
            window.minsize.assert_called_with(1600, 1000)
        # A roomy window grows on a large screen, and never shrinks on a small one.
        for screen, size in (
            ((2560, 1440), "1600x1008"),
            ((1920, 1080), "1344x820"),
            ((3840, 1080), "1344x820"),  # two displays side by side on X11
            ((1366, 768), "1280x688"),
        ):
            window.winfo_screenwidth.return_value, window.winfo_screenheight.return_value = screen
            with patch.object(ui, "layout_scale", return_value=1):
                ui.fit_window(window, 1280, 820, roomy=True)
            window.geometry.assert_called_with(size)

    def test_checkbox_edges_stand_out_on_every_side(self):
        from tk_support import tk_root

        root = tk_root()
        self.addCleanup(root.destroy)
        ui.configure(root)
        ui.configure(root)  # a rebuilt screen keeps the same images
        size = ui.px(root, 15)
        unchecked, checked, *_ = root._spsheet_check_images

        def colour(image, x, y):
            return "#%02x%02x%02x" % image.get(x, y)

        middle = size // 2
        for x, y in ((0, middle), (size - 1, middle), (middle, 0), (middle, size - 1)):
            self.assertEqual(colour(unchecked, x, y), ui.BORDER)
        self.assertEqual(colour(unchecked, middle, middle), ui.PAPER)
        self.assertEqual(colour(checked, 1, 1), ui.BLUE)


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
