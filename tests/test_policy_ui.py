import os
import tempfile
import tkinter as tk
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from spsheet_core import access, permissions, review_style


@unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
class PolicyEditorTest(unittest.TestCase):
    def setUp(self):
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = access.Store(Path(self.temp.name) / "history.sqlite")
        self.addCleanup(self.store.db.close)

    def editor(self, on_saved, *, embedded=False):
        root = tk.Tk()
        self.addCleanup(lambda: root.destroy() if root.winfo_exists() else None)
        root.title("spsheet-test-policy-expiry")
        root.geometry("900x680")
        review_style.configure(root)
        editor = permissions.PermissionEditor(
            root, "synthetic-book", {}, store=self.store, on_saved=on_saved,
            embedded=embedded, confirm_before_save=False, auto_load_scopes=False,
        )
        editor.pack(fill="both", expand=True)
        root.update()
        return editor, root

    def test_expiry_after_open_is_not_renewed_by_an_unrelated_save(self):
        now = int(time.time())
        expires = now + 120
        self.store.update("synthetic-book", {"structure": ("許可", expires)})
        saved = {}
        with patch("spsheet_core.permissions.time.time", side_effect=[now, expires + 1]):
            editor, root = self.editor(lambda payload: saved.update(payload) or True)
            if __name__ == "__main__":
                from tk_screenshot import capture_tk_window
                capture_tk_window(root, "policy-expired-permission.png")
            self.assertEqual(editor.controls["structure"].get(), "許可")
            editor.duration.set("7日")
            editor.disclosure_choice.set("詳細")
            self.assertTrue(editor.save())
        self.assertEqual(saved["__dirty_fields__"], ("ceiling",))
        self.assertEqual(saved["__changes__"], {})
        result = self.store.compare_update(
            "synthetic-book", saved["__policy_snapshot__"], saved["__dirty_fields__"],
            saved["__changes__"], disclosure=saved["__disclosure__"],
        )
        self.assertIsInstance(result, access.PolicyUpdated)
        self.assertEqual(self.store.rules("synthetic-book")["structure"], ("許可", expires))
        self.assertEqual(self.store.snapshot_policy("synthetic-book", now=expires + 1).mode("structure"), "確認")

    def test_expired_rule_can_be_explicitly_cleared_with_revoke_all(self):
        self.store.update("synthetic-book", {"structure": ("許可", 90)})
        editor, _root = self.editor(lambda payload: True)
        self.assertEqual(editor.controls["structure"].get(), "確認")
        with patch("spsheet_core.permissions.messagebox.askyesno", return_value=True):
            self.assertTrue(editor.save(revoke=True))
        self.assertEqual(editor.result["__changes__"], {"structure": ("確認", 0)})

    def test_user_reselecting_a_permission_explicitly_sets_a_new_expiry(self):
        self.store.update("synthetic-book", {"structure": ("許可", int(time.time()) - 1)})
        editor, _root = self.editor(lambda payload: True)
        control = editor.controls["structure"]
        self.assertEqual(control.get(), "確認")
        control.set("許可")
        control.event_generate("<<ComboboxSelected>>")
        self.assertTrue(editor.save())
        mode, expiry = editor.result["__changes__"]["structure"]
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
        control = editor.controls["structure"]
        control.set("許可")
        control.event_generate("<<ComboboxSelected>>")
        editor.duration.set("無期限")
        self.assertTrue(editor.save())
        self.assertEqual(saved["__changes__"], {"structure": ("許可", 0)})
        result = self.store.compare_update(
            "synthetic-book", saved["__policy_snapshot__"], saved["__dirty_fields__"],
            saved["__changes__"],
        )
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
        control = editor.controls["structure"]
        control.set("許可")
        control.event_generate("<<ComboboxSelected>>")
        control.set("確認")
        control.event_generate("<<ComboboxSelected>>")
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

    def test_zero_difference_modal_save_returns_empty_result_without_policy_write(self):
        saved = []
        editor, _root = self.editor(lambda payload: saved.append(payload) or True)
        revision = self.store.policy_revision("synthetic-book")
        self.assertTrue(editor.save())
        self.assertEqual(saved, [{}])
        self.assertEqual(self.store.policy_revision("synthetic-book"), revision)


if __name__ == "__main__":
    unittest.main()
