import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from spsheet_core import access, access_scopes, permissions, review_style
from tk_support import tk_root


class PolicyEditorTest(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = access.Store(folder / "history.sqlite")
        self.addCleanup(self.store.db.close)

    def editor(self, on_saved, *, embedded=False):
        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        root.title("spsheet-test-policy-expiry")
        root.geometry("900x680")
        review_style.configure(root)
        editor = permissions.PermissionEditor(
            root,
            "synthetic-book",
            {},
            store=self.store,
            on_saved=on_saved,
            embedded=embedded,
            confirm_before_save=False,
            auto_load_scopes=False,
        )
        editor.pack(fill="both", expand=True)
        root.update()
        return editor, root

    def test_discarding_a_draft_tells_the_host(self):
        editor, _root = self.editor(lambda payload: True, embedded=True)
        editor.on_reset = Mock()
        editor.controls["structure"].set("禁止")
        editor.reset_draft()
        editor.on_reset.assert_called_once_with()
        self.assertFalse(editor.is_dirty())

    def test_storeless_baseline_treats_expired_grant_as_shown_confirmation(self):
        now = int(time.time())
        self.assertEqual(permissions._shown_mode("structure", "許可", now - 1, now=now), "確認")
        self.assertEqual(permissions._shown_mode("structure", "許可", now + 60, now=now), "許可")
        self.assertEqual(permissions._shown_mode("edit", "許可", 0, now=now), "確認")
        editor = object.__new__(permissions.PermissionEditor)
        editor.policy_snapshot = None
        editor.rules = {"structure": ("許可", now - 1), "edit": ("禁止", 0)}
        editor.rule_touched = set()
        controls = {action: Mock() for action in editor.rules}
        controls["structure"].get.return_value = "確認"
        controls["edit"].get.return_value = "禁止"
        editor.controls = controls
        with patch("spsheet_core.permissions.time.time", return_value=now):
            self.assertFalse(editor._edited("structure", controls["structure"]))
            self.assertFalse(editor.is_dirty())

    def test_storeless_baseline_stays_fixed_when_grant_expires_while_open(self):
        now = int(time.time())
        expires = now + 60
        editor = object.__new__(permissions.PermissionEditor)
        editor.policy_snapshot = None
        editor.rules = {"structure": ("許可", expires), "edit": ("禁止", 0)}
        editor.rule_touched = set()
        controls = {"structure": Mock(), "edit": Mock()}
        controls["structure"].get.return_value = "許可"
        controls["edit"].get.return_value = "禁止"
        editor.controls = controls
        editor.store = None
        editor.embedded = False
        editor.confirm_before_save = False
        editor.result = {}
        saved = []
        editor.on_saved = lambda payload: saved.append(payload) or True
        with patch("spsheet_core.permissions.time.time", return_value=now):
            self.assertFalse(editor.is_dirty())
        with patch("spsheet_core.permissions.time.time", return_value=expires + 1):
            self.assertFalse(editor._edited("structure", controls["structure"]))
            self.assertFalse(editor.is_dirty())
            editor.rule_touched.add("edit")
            controls["edit"].get.return_value = "確認"
            self.assertTrue(editor.save())
        self.assertEqual(saved, [{"rules": {"edit": ("確認", 0)}}])

    def test_expiry_after_open_is_not_renewed_by_an_unrelated_save(self):
        now = int(time.time())
        expires = now + 120
        self.store.update("synthetic-book", {"structure": ("許可", expires)})
        saved = {}
        with patch("spsheet_core.permissions.time.time", side_effect=[now, expires + 1]):
            editor, root = self.editor(lambda payload: saved.update(payload) or True)
            self.assertEqual(editor.controls["structure"].get(), "許可")
            editor.duration.set("7日")
            editor.auto_disclosure_choice.set(permissions.DISCLOSURE_FULL)
            self.assertTrue(editor.save())
        # Only the snapshot and the one changed value travel; no rules key
        # means no rule is touched (the expired grant is not renewed).
        self.assertEqual(set(saved), {"base", "auto_disclosure"})
        self.assertEqual(saved["auto_disclosure"], "full")
        result = self.store.apply_draft("synthetic-book", saved)
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("synthetic-book")["structure"], ("許可", expires))
        self.assertEqual(self.store.snapshot_policy("synthetic-book", now=expires + 1).mode("structure"), "確認")

    def test_expired_rule_can_be_explicitly_cleared_with_revoke_all(self):
        self.store.update("synthetic-book", {"structure": ("許可", 90)})
        editor, _root = self.editor(lambda payload: True)
        self.assertEqual(editor.controls["structure"].get(), "確認")
        with patch("spsheet_core.permissions.messagebox.askyesno", return_value=True):
            self.assertTrue(editor.save(revoke=True))
        self.assertEqual(editor.result["rules"], {"structure": ("確認", 0)})

    def test_user_reselecting_a_permission_explicitly_sets_a_new_expiry(self):
        self.store.update("synthetic-book", {"structure": ("許可", int(time.time()) - 1)})
        editor, _root = self.editor(lambda payload: True)
        control = editor.controls["structure"]
        self.assertEqual(control.get(), "確認")
        editor.rule_buttons["structure"]["許可"].invoke()
        self.assertTrue(editor.save())
        mode, expiry = editor.result["rules"]["structure"]
        self.assertEqual(mode, "許可")
        self.assertGreater(expiry, int(time.time()))

    def test_expiry_label_refreshes_and_explicit_permanent_grant_saves(self):
        now = int(time.time())
        expires = now - 60
        self.store.update("synthetic-book", {"structure": ("許可", expires)})
        saved = {}
        editor, _root = self.editor(lambda payload: saved.update(payload) or True)
        label = editor.expiry_labels["structure"]
        self.assertIn("期限切れ", label.cget("text"))
        editor.rule_buttons["structure"]["許可"].invoke()
        editor.duration.set("無期限")
        self.assertTrue(editor.save())
        self.assertEqual(saved["rules"], {"structure": ("許可", 0)})
        result = self.store.apply_draft("synthetic-book", saved)
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(result.snapshot.mode("structure"), "許可")

    def test_expiry_label_updates_when_open_editor_is_reset_after_expiry(self):
        expires = int(time.time()) + 60
        self.store.update("synthetic-book", {"structure": ("許可", expires)})
        editor, _root = self.editor(lambda payload: True)
        label = editor.expiry_labels["structure"]
        self.assertNotIn("期限切れ", label.cget("text"))
        with patch("spsheet_core.permissions.time.time", return_value=expires + 1):
            editor.reset_draft()
        self.assertIn("期限切れ", label.cget("text"))

    def test_zero_difference_embedded_save_clears_touched_draft_once(self):
        editor, _root = self.editor(lambda payload: True, embedded=True)
        editor.rule_buttons["structure"]["許可"].invoke()
        editor.rule_buttons["structure"]["確認"].invoke()
        self.assertTrue(editor.is_dirty())
        with patch.object(editor, "reset_draft", wraps=editor.reset_draft) as reset:
            self.assertTrue(editor.save())
        self.assertEqual(reset.call_count, 1)
        self.assertFalse(editor.is_dirty())

    def test_embedded_expiry_only_change_explains_that_nothing_was_saved(self):
        self.store.update("synthetic-book", {"structure": ("許可", int(time.time()) + 600)})
        saved = []
        editor, _root = self.editor(lambda payload: saved.append(payload) or True, embedded=True)
        editor.duration.set("7日")
        self.assertTrue(editor.save())
        self.assertEqual(saved, [])
        self.assertIn("期限だけでは保存しません", editor.status_var.get())
        self.assertEqual(editor.duration.get(), "7日")

    def test_conflict_names_changed_rules_and_expiry_has_its_own_message(self):
        editor, root = self.editor(lambda payload: True, embedded=True)
        self.store.update("synthetic-book", {"cells": ("禁止", 0)})
        editor.show_conflict(self.store.snapshot_policy("synthetic-book"))
        self.assertIn("「競合の内容」", editor.status_var.get())
        self.assertNotIn(" v", editor.status_var.get())
        with patch("spsheet_core.permissions.messagebox.showinfo") as shown:
            editor.show_conflict_details()
        self.assertIn(permissions.LABELS["cells"], shown.call_args.args[1])
        self.assertNotIn("cells", shown.call_args.args[1])
        editor.show_conflict(self.store.snapshot_policy("synthetic-book"), expired=True)
        self.assertIn("期限が切れた許可", editor.status_var.get())

    def test_auto_disclosure_editable_only_when_structure_is_auto_approved(self):
        saved = []
        editor, _root = self.editor(lambda payload: saved.append(payload) or True)
        buttons = editor.auto_disclosure_buttons
        structure = editor.controls["structure"]
        self.assertEqual(structure.get(), "確認")
        self.assertTrue(all(b.instate(["disabled"]) for b in buttons.values()))
        editor.auto_disclosure_choice.set(permissions.DISCLOSURE_FULL)
        self.assertEqual(editor._changed_settings(), {})
        self.assertFalse(editor.is_dirty())

        editor.rule_buttons["structure"]["許可"].invoke()
        self.assertTrue(all(b.instate(["!disabled"]) for b in buttons.values()))
        self.assertEqual(editor._changed_settings(), {"auto_disclosure": "full"})
        self.assertTrue(editor.save())
        payload = saved[-1]
        self.assertEqual(payload["auto_disclosure"], "full")
        self.assertNotIn("disclosure", payload)

        editor.rule_buttons["structure"]["禁止"].invoke()
        self.assertTrue(all(b.instate(["disabled"]) for b in buttons.values()))
        self.assertNotIn("auto_disclosure", editor._changed_settings())

    def test_auto_disclosure_shows_effective_snapshot_auto(self):
        self.store.update("synthetic-book", {"structure": ("許可", int(time.time()) + 3600)}, auto_disclosure="full")
        editor, _root = self.editor(lambda payload: True)
        self.assertEqual(editor.auto_disclosure_choice.get(), permissions.DISCLOSURE_FULL)
        self.store.update("synthetic-book", {}, auto_disclosure="limited")
        editor.reset_draft()
        self.assertEqual(editor.auto_disclosure_choice.get(), permissions.DISCLOSURE_LIMITED)

    def test_registered_row_range_shows_its_range_in_scope_summary(self):
        self.store.update("synthetic-book", {}, headers={(21, 42, 2, 4)})
        editor, _root = self.editor(lambda payload: True)
        detail = editor.scope_detail_var.get()
        self.assertIn("B42:D42", detail)
        self.assertIn("21", detail)

    def test_registered_tab_name_follows_structure_auto(self):
        # The scope summary reports the structure auto approval, and the
        # editor saves no tab-name setting of its own.
        self.store.update(
            "synthetic-book",
            {"header": ("許可", 0), "structure": ("許可", 0)},
            headers={(0, 1, 1, 2)},
            auto_disclosure="full",
        )
        saved = {}
        editor, _root = self.editor(lambda payload: saved.update(payload) or True)
        self.assertTrue(editor._structure_auto_full())
        self.assertNotIn("header_tab_names", editor._changed_settings())
        self.assertIn("構造の自動承認に従う", editor.scope_detail_var.get())
        editor.rule_buttons["structure"]["確認"].invoke()
        self.assertFalse(editor._structure_auto_full())
        self.store.update("synthetic-book", {}, auto_disclosure="limited")
        editor.reset_draft()
        self.assertFalse(editor._structure_auto_full())

    def test_header_tab_names_confirmation_names_the_tab_name_choice(self):
        self.store.update("synthetic-book", {"structure": ("許可", 0)}, headers={(0, 1, 1, 2)}, auto_disclosure="full")
        editor, _root = self.editor(lambda payload: True)
        editor.confirm_before_save = True
        editor.header_values = {(0, 2, 1, 3)}
        with patch("spsheet_core.permissions.messagebox.askyesno", return_value=True) as confirm:
            self.assertTrue(editor.save())
        prompt = confirm.call_args.args[1]
        self.assertIn("タブ名", prompt)
        self.assertIn("構造の自動承認に従う", prompt)
        self.assertIn("含める", prompt)
        self.assertNotIn("header_tab_names", editor.result)

    def test_one_sided_scope_edit_saves_only_the_edited_scope(self):
        self.store.update("synthetic-book", {}, headers={(0, 1, 1, 2)}, append_ids={7})
        saved = {}
        editor, _root = self.editor(lambda payload: saved.update(payload) or True)
        editor.header_values = {(0, 2, 1, 3)}
        self.assertTrue(editor.save())
        self.assertEqual(saved["headers"], {(0, 2, 1, 3)})
        self.assertNotIn("append_ids", saved)
        result = self.store.apply_draft("synthetic-book", saved)
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.headers("synthetic-book"), {(0, 2, 1, 3)})
        self.assertEqual(self.store.append_ids("synthetic-book"), {7})

    def test_clearing_one_scope_saves_an_empty_set_not_an_absent_key(self):
        self.store.update("synthetic-book", {}, headers={(0, 1, 1, 2)}, append_ids={7})
        saved = {}
        editor, _root = self.editor(lambda payload: saved.update(payload) or True)
        editor.header_values = set()
        self.assertTrue(editor.save())
        self.assertEqual(saved["headers"], set())
        self.assertNotIn("append_ids", saved)
        result = self.store.apply_draft("synthetic-book", saved)
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.headers("synthetic-book"), set())
        self.assertEqual(self.store.append_ids("synthetic-book"), {7})

    def test_prior_save_from_another_screen_conflicts_and_keeps_stored_value(self):
        editor, _root = self.editor(lambda payload: True)
        editor.rule_buttons["structure"]["禁止"].invoke()
        self.assertTrue(editor.save())
        self.store.update("synthetic-book", {"cells": ("禁止", 0)})
        result = self.store.apply_draft("synthetic-book", editor.result)
        self.assertIsInstance(result, access.PolicyConflict)
        self.assertEqual(self.store.mode("synthetic-book", "structure"), "確認")

    def test_reset_draft_cancels_scope_edits_back_to_the_snapshot(self):
        self.store.update("synthetic-book", {}, headers={(0, 1, 1, 2)}, append_ids={7})
        editor, _root = self.editor(lambda payload: True)
        editor.header_values = set()
        editor.append_values = set()
        self.assertTrue(editor.is_dirty())
        editor.reset_draft()
        self.assertEqual(editor.header_values, {(0, 1, 1, 2)})
        self.assertEqual(editor.append_values, {7})
        self.assertFalse(editor.is_dirty())

    def test_zero_difference_modal_save_returns_empty_result_without_policy_write(self):
        saved = []
        editor, _root = self.editor(lambda payload: saved.append(payload) or True)
        revision = self.store.policy_revision("synthetic-book")
        self.assertTrue(editor.save())
        self.assertEqual(saved, [{}])
        self.assertEqual(self.store.policy_revision("synthetic-book"), revision)

    def test_scope_and_permissions_dialog_unsaved_helpers(self):
        h1 = {(0, 1, 1, 2)}
        h2 = {(0, 2, 1, 3)}
        a1 = {7}
        a2 = {7, 8}
        self.assertEqual(
            permissions.scope_dialog_unsaved_items(
                h1,
                set(h1),
                a1,
                set(a1),
                range_text="  ",
            ),
            (),
        )
        self.assertEqual(
            permissions.scope_dialog_unsaved_items(
                h1,
                h2,
                a1,
                set(a1),
            ),
            ("選択の変更",),
        )
        self.assertEqual(
            permissions.scope_dialog_unsaved_items(
                h1,
                set(h1),
                a1,
                a2,
            ),
            ("選択の変更",),
        )
        self.assertEqual(
            permissions.scope_dialog_unsaved_items(
                h1,
                set(h1),
                a1,
                set(a1),
                range_text="B42:D42",
            ),
            ("入力した内容",),
        )
        self.assertEqual(
            permissions.scope_dialog_unsaved_items(
                h1,
                h2,
                a1,
                set(a1),
                range_text="B42:D42",
            ),
            ("選択の変更", "入力した内容"),
        )
        self.assertEqual(
            permissions.scope_dialog_unsaved_items(
                h1,
                set(h1),
                a1,
                set(a1),
                row_text="42",
            ),
            ("入力した内容",),
        )
        self.assertEqual(permissions.permissions_dialog_unsaved_items(False), ())
        self.assertEqual(permissions.permissions_dialog_unsaved_items(True), ("選択の変更",))

    def test_a1_header_range_column_names_are_bounded_like_cell_references(self):
        self.assertEqual(access_scopes.parse_header_range(" zzz1 : ZZZ1 "), (1, 18_278, 18_278))
        for invalid in ("AAAA1", "A1:AAAA1", "A" * 100_000 + "1", "A" + "1" * 100_000):
            with self.subTest(length=len(invalid)), self.assertRaises(ValueError) as caught:
                access_scopes.parse_header_range(invalid)
            self.assertIn("A1形式", str(caught.exception))

    def test_duration_hints_and_numeric_header_scope_helpers(self):
        self.assertIn("30日", permissions.duration_short_hint("既存の期限を維持"))
        self.assertIn("取り消すまで", permissions.duration_short_hint("無期限"))
        self.assertIn("選び直した", permissions.duration_short_hint("7日"))
        self.assertIn("毎回確認", permissions.duration_hint_text("7日"))

        self.assertEqual(permissions.parse_numeric_header_range("42", "2", "4"), (42, 2, 4))
        self.assertEqual(permissions.parse_numeric_header_range(" 5 ", "27", ""), (5, 27, 27))
        for bad in (
            ("0", "1", "2"),
            ("1", "0", "2"),
            ("1", "4", "2"),
            ("1", "1", "99999"),
            ("", "1", "2"),
            ("1", "A", "2"),
            ("４", "1", "2"),
            ("-1", "1", "2"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                permissions.parse_numeric_header_range(*bad)

        tab = {"id": 21, "name": "受付", "rows": 10, "columns": 8}
        resolved = permissions.resolve_header_scope_input(
            input_mode="numeric",
            tab=tab,
            row_text="3",
            first_col_text="2",
            last_col_text="4",
        )
        self.assertEqual(resolved, (21, 3, 2, 4))
        self.assertEqual(
            permissions.resolve_header_scope_input(input_mode="a1", tab=tab, a1_text="B3:D3"),
            resolved,
        )
        interpreted = permissions.header_scope_interpretation(tab, 3, 2, 4)
        for part in ("受付", "21", "3 行目", "2〜4 列目", "B3:D3"):
            self.assertIn(part, interpreted)
        single = permissions.header_scope_interpretation(tab, 3, 2, 2)
        self.assertIn("B3", single)
        self.assertNotIn("〜", single)
        with self.assertRaises(ValueError):
            permissions.resolve_header_scope_input(
                input_mode="numeric",
                tab=tab,
                row_text="11",
                first_col_text="1",
            )
        with self.assertRaises(ValueError):
            permissions.resolve_header_scope_input(
                input_mode="numeric",
                tab=tab,
                row_text="1",
                first_col_text="9",
            )
        with self.assertRaises(ValueError):
            permissions.resolve_header_scope_input(
                input_mode="numeric",
                tab=None,
                row_text="1",
                first_col_text="1",
            )
        self.assertFalse(permissions.scope_add_ready(None, None))
        self.assertFalse(permissions.scope_add_ready(resolved, None))
        self.assertFalse(permissions.scope_add_ready(resolved, (21, 4, 2, 4)))
        self.assertTrue(permissions.scope_add_ready(resolved, resolved))

    def test_scope_dialog_requires_interpretation_confirmation_and_resets_on_edit(self):
        import tkinter as tk

        from tk_support import find_named, pump

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        review_style.configure(root)
        root.update()
        tabs = [{"id": 21, "name": "受付", "rows": 10, "columns": 8}]

        def wait_window(_parent, window):
            pump(window, 3)
            row_entry = find_named(window, "scope_row")
            col_start = find_named(window, "scope_col_start")
            col_end = find_named(window, "scope_col_end")
            preview = find_named(window, "scope_preview")
            confirm = find_named(window, "scope_confirm")
            add_btn = find_named(window, "scope_add")
            tree = find_named(window, "scope_tree")

            row_entry.insert(0, "2")
            col_start.insert(0, "2")
            col_end.insert(0, "4")
            pump(window, 2)
            self.assertIn("B2:D2", preview.cget("text"))
            self.assertIn("受付", preview.cget("text"))
            self.assertTrue(confirm.instate(["!disabled"]))
            self.assertTrue(add_btn.instate(["disabled"]))
            # Pressing Enter before checking confirmation must not add the range.
            with patch("tkinter.messagebox.showinfo"):
                row_entry.event_generate("<Return>", when="tail")
                pump(window, 2)
            self.assertEqual(tree.get_children(), ())

            confirm.invoke()
            pump(window, 2)
            self.assertTrue(add_btn.instate(["!disabled"]))
            # Editing the range invalidates the prior confirmation.
            row_entry.delete(0, "end")
            row_entry.insert(0, "3")
            pump(window, 2)
            self.assertIn("B3:D3", preview.cget("text"))
            self.assertTrue(add_btn.instate(["disabled"]))

            # Out-of-bounds input disables confirmation and adding.
            row_entry.delete(0, "end")
            row_entry.insert(0, "99")
            pump(window, 2)
            self.assertTrue(confirm.instate(["disabled"]))
            self.assertTrue(add_btn.instate(["disabled"]))

            row_entry.delete(0, "end")
            row_entry.insert(0, "3")
            pump(window, 2)
            confirm.invoke()
            add_btn.invoke()
            pump(window, 2)
            self.assertEqual(len(tree.get_children()), 1)
            self.assertIn("伏せる", preview.cget("text"))
            find_named(window, "scope_apply").invoke()

        with patch.object(tk.Misc, "wait_window", wait_window):
            result = permissions.edit_scopes_dialog(
                root,
                "synthetic-book",
                set(),
                set(),
                cached_tabs=tabs,
                auto_load=False,
            )
        self.assertEqual(result[0], {(21, 3, 2, 4)})

    def test_scope_dialog_escape_and_apply_discard_guards(self):
        import tkinter as tk

        from tk_support import find_named, pump

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        review_style.configure(root)
        root.update()

        def send_escape(window):
            if not window.winfo_viewable():
                window.wait_visibility()
            window.focus_force()
            pump(window, 2)
            window.event_generate("<Escape>", when="tail")
            pump(window, 2)

        def wait_window_cancel(_parent, window):
            pump(window, 3)
            # Clean dialog closes without prompting.
            with patch("tkinter.messagebox.askokcancel") as ask:
                send_escape(window)
            ask.assert_not_called()
            self.assertFalse(window.winfo_exists())

        with patch.object(tk.Misc, "wait_window", wait_window_cancel):
            result = permissions.edit_scopes_dialog(root, "synthetic-book", set(), set(), auto_load=False)
        self.assertIsNone(result)

        def wait_window_dirty(_parent, window):
            pump(window, 3)
            entry = find_named(window, "scope_range")
            entry.insert(0, "B42:D42")
            with self.assertRaises(LookupError):
                find_named(window, "scope_tab_names")
            # Modal child open: Esc yields to the child without prompting on parent.
            child = tk.Toplevel(window)
            with patch("tkinter.messagebox.askokcancel") as ask:
                send_escape(window)
            ask.assert_not_called()
            self.assertTrue(window.winfo_exists())
            child.destroy()
            pump(window, 2)
            # Cancelling discard keeps dialog open and preserves the text.
            with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
                send_escape(window)
            ask.assert_called_once()
            self.assertEqual(ask.call_args.kwargs["default"], "cancel")
            self.assertTrue(window.winfo_exists())
            self.assertEqual(entry.get(), "B42:D42")
            # Applying to draft skips discard prompt.
            with patch("tkinter.messagebox.askokcancel") as ask:
                find_named(window, "scope_apply").invoke()
            ask.assert_not_called()

        with patch.object(tk.Misc, "wait_window", wait_window_dirty):
            result = permissions.edit_scopes_dialog(
                root,
                "synthetic-book",
                set(),
                set(),
                auto_load=False,
            )
        self.assertIsNotNone(result)
        self.assertEqual(len(result), 3)

    def test_permissions_dialog_escape_and_save_discard_guards(self):
        import tkinter as tk
        from tkinter import ttk

        from tk_support import find_named, pump, widgets

        root = tk_root()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        review_style.configure(root)
        root.update()

        def send_escape(window):
            if not window.winfo_viewable():
                window.wait_visibility()
            window.focus_force()
            pump(window, 2)
            window.event_generate("<Escape>", when="tail")
            pump(window, 2)

        def wait_window_escape(_parent, window):
            pump(window, 3)
            group = find_named(window, "rule_structure")
            next(
                w for w in widgets(group) if isinstance(w, ttk.Radiobutton) and str(w.cget("value")) == "禁止"
            ).invoke()
            # Nested modal child owns Esc.
            child = tk.Toplevel(window)
            with patch("tkinter.messagebox.askokcancel") as ask:
                send_escape(window)
            ask.assert_not_called()
            child.destroy()
            pump(window, 2)
            # Cancelling discard keeps the dialog open.
            with patch("tkinter.messagebox.askokcancel", return_value=False) as ask:
                send_escape(window)
            ask.assert_called_once()
            self.assertEqual(ask.call_args.kwargs["default"], "cancel")
            self.assertTrue(window.winfo_exists())
            # Confirming save closes without a discard prompt.
            with (
                patch("tkinter.messagebox.askyesno", return_value=True),
                patch("tkinter.messagebox.askokcancel") as ask,
            ):
                find_named(window, "permissions_save").invoke()
            ask.assert_not_called()

        with patch.object(tk.Misc, "wait_window", wait_window_escape):
            permissions.permissions(root, "synthetic-book", {}, store=self.store, auto_load_scopes=False)
        self.assertEqual(self.store.mode("synthetic-book", "structure"), "確認")

    def test_always_reviewed_rows_use_single_deny_checkbox(self):
        saved = {}
        editor, _root = self.editor(lambda payload: saved.update(payload) or True)
        for action in access.ALWAYS_REVIEWED:
            self.assertIn(action, editor.rule_checks)
            self.assertNotIn(action, editor.rule_buttons)
            self.assertEqual(editor.controls[action].get(), "確認")
        # Toggling writes the standard "禁止" / "確認" values to the draft.
        editor.rule_checks["cells"].invoke()
        self.assertEqual(editor.controls["cells"].get(), "禁止")
        self.assertTrue(editor.is_dirty())
        self.assertTrue(editor.save())
        self.assertEqual(saved["rules"], {"cells": ("禁止", 0)})
        # Reset restores the checkbox state from the snapshot.
        self.store.update("synthetic-book", {"cells": ("禁止", 0)})
        editor.reset_draft()
        self.assertTrue(editor.always_reviewed_vars["cells"].get())
        editor.rule_checks["cells"].invoke()
        self.assertEqual(editor.controls["cells"].get(), "確認")
        self.assertFalse(editor.always_reviewed_vars["cells"].get())


if __name__ == "__main__":
    unittest.main()
