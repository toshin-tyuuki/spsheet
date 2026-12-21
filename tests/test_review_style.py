"""Headless unit tests for the shared Tk helpers in spsheet_core.review_style.

Widgets are fakes that record calls; no Tk root is created. Only the
decision logic of each helper (call order, cancellation, Escape guarding,
column normalisation) is asserted, never layout or widget appearance.
"""
import tkinter as tk
import unittest
from unittest import mock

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


class CancelAfterTest(unittest.TestCase):
    def test_none_is_untouched(self):
        widget = FakeWidget()
        self.assertIsNone(ui.cancel_after(widget, None))
        self.assertEqual(widget.calls, [])

    def test_pending_id_is_cancelled(self):
        widget = FakeWidget()
        self.assertIsNone(ui.cancel_after(widget, "abc"))
        self.assertEqual(widget.calls, [("after_cancel", "abc")])

    def test_destroyed_widget_is_swallowed(self):
        widget = FakeWidget(fail_cancel=True)
        self.assertIsNone(ui.cancel_after(widget, "abc"))


class ScheduleDebouncedTest(unittest.TestCase):
    def test_previous_is_cancelled_then_rescheduled(self):
        widget = FakeWidget()
        callback = lambda: None
        self.assertEqual(ui.schedule_debounced(widget, "old", 180, callback), "new-id")
        self.assertEqual(widget.calls, [("after_cancel", "old"), ("after", 180, callback)])

    def test_no_previous_means_no_cancel(self):
        widget = FakeWidget()
        callback = lambda: None
        ui.schedule_debounced(widget, None, 60, callback)
        self.assertEqual(widget.calls, [("after", 60, callback)])

    def test_none_delay_uses_after_idle(self):
        widget = FakeWidget()
        callback = lambda: None
        self.assertEqual(ui.schedule_debounced(widget, None, None, callback), "idle-id")
        self.assertEqual(widget.calls, [("after_idle", callback)])


class CopyTextTest(unittest.TestCase):
    def test_clear_then_append_in_order(self):
        widget = FakeWidget()
        self.assertTrue(ui.copy_text(widget, "text"))
        self.assertEqual(widget.calls, [("clipboard_clear",), ("clipboard_append", "text")])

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
    def test_binds_escape_grabs_and_focuses(self):
        dialog = FakeDialog(grab_owner=None)
        focus = FakeDialog()
        seen = []
        ui.activate_modal(dialog, on_escape=lambda event: seen.append(event), focus=focus)
        dialog.handler("event")
        self.assertEqual(seen, ["event"])
        self.assertIn(("grab_set",), dialog.calls)
        self.assertIn(("focus_set",), focus.calls)
        self.assertIn(("bind", "<Escape>", dialog.handler), dialog.calls)

    def test_focus_defaults_to_nothing(self):
        dialog = FakeDialog()
        ui.activate_modal(dialog, on_escape=lambda _e: None)
        self.assertNotIn(("focus_set",), dialog.calls)
        self.assertIn(("grab_set",), dialog.calls)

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

    def test_focus_force(self):
        dialog = FakeDialog()
        ui.activate_modal(dialog, focus=dialog, focus_force=True)
        self.assertIn(("focus_force",), dialog.calls)


class FakeParent:
    def __init__(self):
        self.toplevel = object()

    def winfo_toplevel(self):
        return self.toplevel


class FakeToplevel:
    instances = []

    def __init__(self, parent, **kwargs):
        self.parent = parent
        self.kwargs = kwargs
        self.calls = []
        FakeToplevel.instances.append(self)

    def title(self, text):
        self.calls.append(("title", text))

    def transient(self, target):
        self.calls.append(("transient", target))

    def configure(self, **kwargs):
        self.calls.append(("configure", kwargs))


class ModalDialogTest(unittest.TestCase):
    def setUp(self):
        FakeToplevel.instances = []

    def test_transient_to_parent_toplevel_with_name_and_title(self):
        parent = FakeParent()
        with mock.patch.object(ui.tk, "Toplevel", FakeToplevel):
            dialog = ui.modal_dialog(parent, name="some_dialog", title="Title")
        self.assertIs(dialog.parent, parent)
        self.assertEqual(dialog.kwargs, {"name": "some_dialog"})
        self.assertEqual(dialog.calls, [
            ("configure", {"background": ui.PAPER}),
            ("title", "Title"),
            ("transient", parent.toplevel),
        ])

    def test_unnamed_untitled(self):
        parent = FakeParent()
        with mock.patch.object(ui.tk, "Toplevel", FakeToplevel):
            dialog = ui.modal_dialog(parent)
        self.assertEqual(dialog.kwargs, {})
        self.assertEqual(dialog.calls, [
            ("configure", {"background": ui.PAPER}),
            ("transient", parent.toplevel),
        ])

    def test_prepare_modal_sets_paper_background_and_transient(self):
        dialog = FakeToplevel(FakeParent())
        dialog.master = FakeParent()
        ui.prepare_modal(dialog)
        self.assertEqual(dialog.calls, [
            ("configure", {"background": ui.PAPER}),
            ("transient", dialog.master.toplevel),
        ])


class WidgetRectIssuesTest(unittest.TestCase):
    def test_fully_visible_widget_has_no_issues(self):
        self.assertEqual(ui.widget_rect_issues((100, 100, 560, 360), (420, 410, 120, 32), (120, 32)), ())

    def test_tolerance_absorbs_minor_rounding(self):
        self.assertEqual(ui.widget_rect_issues((100, 100, 500, 300), (480, 370, 121, 30), (123, 32)), ())

    def test_collapsed_one_pixel_footer_button_is_detected(self):
        issues = ui.widget_rect_issues((100, 100, 560, 360), (420, 100, 120, 1), (120, 32))
        self.assertIn("squeezed_height", issues)

    def test_zero_size_button_is_collapsed(self):
        issues = ui.widget_rect_issues((100, 100, 560, 360), (420, 420, 120, 0), (120, 32))
        self.assertIn("collapsed", issues)
        self.assertIn("squeezed_height", issues)

    def test_clipped_edges_and_squeezed_width(self):
        issues = ui.widget_rect_issues((100, 100, 300, 200), (90, 95, 320, 215), (340, 215))
        for expected in ("squeezed_width", "clipped_left", "clipped_top", "clipped_right", "clipped_bottom"):
            self.assertIn(expected, issues)

    def test_empty_container_is_reported(self):
        self.assertIn("container_empty", ui.widget_rect_issues((0, 0, 0, 0), (0, 0, 10, 10), (10, 10)))


class ContrastAndThemeGuiTest(unittest.TestCase):
    @staticmethod
    def _contrast(fg, bg):
        def lum(hex_color):
            channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
            return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

        high, low = sorted((lum(fg), lum(bg)), reverse=True)
        return (high + 0.05) / (low + 0.05)

    def test_disabled_button_contrast_meets_aa(self):
        self.assertGreaterEqual(self._contrast(ui.DISABLED_FG, ui.DISABLED_BG), 4.5)

    def test_font_hierarchy_and_named_font_survives_toplevel_destroy(self):
        from tkinter import font as tkfont
        from tk_support import tk_root

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        ui.configure(root)
        sizes = {
            name: tkfont.nametofont(name, root).actual("size")
            for name in (ui.HINT_FONT, ui.BODY_FONT, ui.BOLD_FONT, ui.SUBTITLE_FONT, ui.TITLE_FONT)
        }
        self.assertEqual(sizes[ui.HINT_FONT], 9)
        self.assertEqual(sizes[ui.BODY_FONT], 10)
        self.assertEqual(sizes[ui.BOLD_FONT], 10)
        self.assertEqual(sizes[ui.SUBTITLE_FONT], 12)
        self.assertEqual(sizes[ui.TITLE_FONT], 16)
        self.assertLessEqual(sizes[ui.BODY_FONT], sizes[ui.BOLD_FONT])
        self.assertNotEqual(ui.font_family(root), "TkDefaultFont")

        child = tk.Toplevel(root)
        font_name = ui.named_font(child, "SpsheetTempFontTest", size=9)
        self.assertIn(font_name, tkfont.names(root))
        child.destroy()
        self.assertIn(font_name, tkfont.names(root))

    def test_tooltip_is_modeless_and_does_not_block_escape(self):
        from tkinter import font as tkfont, ttk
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

    def test_scrollable_frame_keeps_remaining_height_after_forgetting_sibling(self):
        from tkinter import ttk
        from tk_support import pump, tk_root

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        ui.configure(root)
        scroller = ui.ScrollableFrame(root)
        scroller.pack(fill="both", expand=True)
        fixed = ttk.Entry(scroller.inner)
        fixed.pack(fill="x", pady=4)
        extra = ttk.Frame(scroller.inner, height=120)
        extra.pack_propagate(False)
        extra.pack(fill="x")
        pump(root, 4)
        with_extra = scroller.content_height()
        self.assertGreaterEqual(with_extra, 120)

        extra.pack_forget()
        pump(root, 4)
        without_extra = scroller.content_height()
        self.assertGreater(without_extra, 0)
        self.assertGreaterEqual(without_extra, fixed.winfo_reqheight())
        self.assertLess(without_extra, with_extra)

        extra.pack(fill="x")
        pump(root, 4)
        self.assertGreaterEqual(scroller.content_height(), with_extra - 2)


class FakeTree:
    instances = []

    def __init__(self, master, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.headings = []
        self.columns_set = []
        self.packs = []
        FakeTree.instances.append(self)

    def heading(self, key, **kwargs):
        self.headings.append((key, kwargs))

    def column(self, key, **kwargs):
        self.columns_set.append((key, kwargs))

    def pack(self, **kwargs):
        self.packs.append(kwargs)


class FakeFrame:
    instances = []

    def __init__(self, master=None, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.packs = []
        FakeFrame.instances.append(self)

    def pack(self, **kwargs):
        self.packs.append(kwargs)


class TreeviewTest(unittest.TestCase):
    def setUp(self):
        FakeTree.instances = []
        FakeFrame.instances = []

    def build(self, columns, **kwargs):
        scrolls = []
        with mock.patch.object(ui.ttk, "Treeview", FakeTree), \
                mock.patch.object(ui, "scroll_when_needed", lambda tree, axis="y", **kw: scrolls.append(axis)):
            tree = ui.treeview(FakeParent(), columns, **kwargs)
        return tree, scrolls

    def test_columns_headings_and_scrollbars(self):
        tree, scrolls = self.build(
            (("sheet", "シート", 150, False, 56), ("value", "値", 420, True, 56)),
            name="t", height=4)
        self.assertEqual(tree.kwargs["columns"], ("sheet", "value"))
        self.assertEqual(tree.kwargs["name"], "t")
        self.assertEqual(tree.kwargs["height"], 4)
        self.assertEqual(tree.kwargs["show"], "headings")
        self.assertEqual(tree.headings, [
            ("sheet", {"text": "シート", "anchor": "w"}),
            ("value", {"text": "値", "anchor": "w"}),
        ])
        self.assertEqual(tree.columns_set, [
            ("sheet", {"width": 150, "stretch": False, "minwidth": 56}),
            ("value", {"width": 420, "stretch": True, "minwidth": 56}),
        ])
        self.assertEqual(scrolls, ["y", "x"])
        self.assertEqual(tree.packs, [{"side": "left", "fill": "both", "expand": True}])

    def test_explicit_minwidth_none_anchor_and_no_scroll(self):
        tree, scrolls = self.build((("digest", "項目", 350, True, None, None),), minwidth=44, scroll="")
        self.assertEqual(tree.headings, [("digest", {"text": "項目"})])
        # An explicit spec minwidth (even None) wins over the helper default.
        self.assertEqual(tree.columns_set, [("digest", {"width": 350, "stretch": True})])
        self.assertEqual(scrolls, [])

    def test_helper_minwidth_fills_short_specs(self):
        tree, _scrolls = self.build((("digest", "項目", 350, True),), minwidth=44, scroll="")
        self.assertEqual(tree.columns_set, [("digest", {"width": 350, "stretch": True, "minwidth": 44})])

    def test_no_minwidth_omitted(self):
        tree, _scrolls = self.build((("a", "A", 100),), scroll="y")
        self.assertEqual(tree.columns_set, [("a", {"width": 100, "stretch": True})])

    def test_wrap_creates_packed_frame(self):
        with mock.patch.object(ui.ttk, "Treeview", FakeTree), \
                mock.patch.object(ui.ttk, "Frame", FakeFrame), \
                mock.patch.object(ui, "scroll_when_needed", lambda *a, **kw: None):
            parent = FakeParent()
            tree = ui.treeview(parent, (("a", "A", 100),), wrap=True)
        self.assertEqual(len(FakeFrame.instances), 1)
        frame = FakeFrame.instances[0]
        self.assertIs(frame.master, parent)
        self.assertEqual(frame.packs, [{"fill": "both", "expand": True}])
        self.assertIs(tree.master, frame)


class FakeButton:
    instances = []

    def __init__(self, master, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.packs = []
        FakeButton.instances.append(self)

    def pack(self, **kwargs):
        self.packs.append(kwargs)


class ButtonRowTest(unittest.TestCase):
    def setUp(self):
        FakeFrame.instances = []
        FakeButton.instances = []

    def test_specs_packed_in_order(self):
        def command():
            pass

        with mock.patch.object(ui.ttk, "Frame", FakeFrame), \
                mock.patch.object(ui.ttk, "Button", FakeButton):
            row, buttons = ui.button_row(
                FakeParent(),
                (
                    {"key": "back", "text": "戻る", "command": command, "pack": {"side": "left"}},
                    {"key": "ok", "text": "確定", "command": command, "style": "Primary.TButton",
                     "pack": {"side": "right", "padx": 8}},
                ),
                side="bottom", fill="x", pady=(10, 0))
        self.assertEqual(row.packs, [{"side": "bottom", "fill": "x", "pady": (10, 0)}])
        self.assertEqual([b.kwargs["text"] for b in FakeButton.instances], ["戻る", "確定"])
        self.assertEqual(FakeButton.instances[1].kwargs["style"], "Primary.TButton")
        self.assertEqual(buttons["back"].packs, [{"side": "left"}])
        self.assertEqual(buttons["ok"].packs, [{"side": "right", "padx": 8}])
        self.assertIs(buttons["ok"], FakeButton.instances[1])


if __name__ == "__main__":
    unittest.main()
