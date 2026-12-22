import tempfile
import tkinter as tk
from contextlib import chdir
from pathlib import Path
from tkinter import messagebox, ttk
from unittest.mock import patch

from spsheet_auto import cli
from spsheet_core import access, projects
from spsheet_core.permissions import PermissionEditor, edit_scopes_dialog
from spsheet_core.permissions import permissions as permissions_dialog
from spsheet_write.engine import Store as WriteStore
from tk_screenshot import capture_tk_window
from tk_support import find_named, run_with_driver, select_tab, widgets

WINDOWS = {
    "spsheet  |  許可の管理": "spsheet-test-permissions-dashboard",
    "未保存の変更": "spsheet-test-permissions-dirty",
    "依頼の詳細": "spsheet-test-attempt-detail",
    "許可の設定": "spsheet-test-permissions-modal",
    "範囲ごとの許可": "spsheet-test-scope-dialog",
}
original_title = tk.Wm.title


def test_title(window, value=None):
    if value in WINDOWS:
        value = WINDOWS[value]
    return original_title(window, value)


def probe():
    temp = tempfile.TemporaryDirectory(prefix="spsheet-manage-ui-")
    dbpath = Path(temp.name) / "history.sqlite"
    store = WriteStore(dbpath)
    book = "synthetic-ledger-0123456789"
    store.register_book(book, "合成 経理台帳")
    store.update(book, {"structure": ("許可", 0), "delete": ("禁止", 0)}, auto_disclosure="limited")
    store.log(book, "取得", "構造")
    store.create_attempt(
        book,
        "sheets_write",
        request_ref="R-" + "a" * 32,
        proposal_ref="b" * 64,
        state="UNKNOWN",
        selected_count=3,
        unselected_count=1,
    )
    second = "synthetic-ledger-9876543210"
    store.register_book(second, "合成 入金台帳")
    store.update(second, {"structure": ("確認", 0)})
    original_mainloop = tk.Tk.mainloop

    def mainloop(root, *args, **kwargs):
        def on_dialog(action, tries=50):
            # The dialog opens inside an event handler; wait for it instead of guessing a delay.
            try:
                dialog = find_named(root, "unsaved_dialog")
            except LookupError:
                if not tries:
                    raise
                root.after(100, on_dialog, action, tries - 1)
                return
            action(dialog)

        root.geometry("1120x720")
        root.update()
        capture_tk_window(root, "manage-permissions-1120.png")
        root.geometry("1280x800")
        root.update()
        capture_tk_window(root, "synthetic-permissions-overview.png")

        def dirty_refresh():
            editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
            editor.controls["structure"].set("禁止")

            def continue_dialog(dialog):
                capture_tk_window(dialog, "synthetic-permissions-dirty-refresh.png")
                find_named(dialog, "back").invoke()

            root.after(100, on_dialog, continue_dialog)
            root.event_generate("<F5>")
            root.after(1500, save_after_switch)

        def save_after_switch():
            editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
            editor.controls["structure"].set("禁止")
            tree = find_named(root, "book_table")

            def save_dialog(dialog):
                find_named(dialog, "save").invoke()

            root.after(100, on_dialog, save_dialog)
            tree.selection_set(second)
            tree.event_generate("<<TreeviewSelect>>")
            root.after(350, conflict_save)

        def conflict_save(tries=50):
            editor = next((item for item in widgets(root) if isinstance(item, PermissionEditor)), None)
            if editor is None or editor.book != second:
                # Saving and switching books finish asynchronously; wait for the switch.
                if not tries:
                    raise AssertionError("the editor did not switch to the second book")
                root.after(100, conflict_save, tries - 1)
                return
            editor.controls["structure"].set("禁止")
            concurrent = access.Store(dbpath)
            try:
                concurrent.update(second, {"append": ("禁止", 0)})
            finally:
                concurrent.db.close()
            editor.save_button.invoke()
            root.update()
            if not editor.is_dirty() or editor.conflict_snapshot is None:
                raise AssertionError(
                    f"CAS conflict did not preserve draft: dirty={editor.is_dirty()}, "
                    f"conflict={editor.conflict_snapshot is not None}, book={editor.book}, "
                    f"revision={editor.policy_snapshot.book_rev}, current={store.policy_revision(editor.book)}"
                )
            capture_tk_window(root, "synthetic-permissions-conflict-draft.png")
            editor.conflict_button.invoke()
            editor.reset_draft()
            notebook = find_named(root, "dashboard_tabs")
            select_tab(notebook, "tab_history")
            root.update()
            if len(store.attempt_history_page(status_class="unresolved")) != 1:
                raise AssertionError("synthetic unresolved attempt missing from management history")
            capture_tk_window(root, "synthetic-permissions-unresolved-history.png")
            history = find_named(root, "history_table")
            history.selection_set(history.get_children()[0])
            root.update()
            shown = [
                item.getvar(str(item.cget("textvariable")))
                if str(item.cget("textvariable"))
                else str(item.cget("text"))
                for item in widgets(root)
                if isinstance(item, ttk.Label)
            ]
            if any(cli.UNSAVED_NOTICES[0] == text for text in shown):
                raise AssertionError("the conflict notice stayed after the draft was discarded")
            root.update_idletasks()
            root.update()
            capture_tk_window(
                root, Path(__file__).resolve().parents[1] / "docs" / "_build" / "screenshots" / "manage-review.png"
            )
            root.geometry("1120x720")
            root.update()
            capture_tk_window(root, "manage-history-1120.png")
            select_tab(notebook, "tab_names")
            root.update()
            capture_tk_window(root, "manage-names-1120.png")
            select_tab(notebook, "tab_history")
            history.selection_set(history.get_children()[0])
            root.update()
            for label in ("copy_diagnostic", "copy_history_book_id", "open_history_sheet"):
                action = find_named(root, label)
                if action.instate(["disabled"]):
                    raise AssertionError(f"history action should be enabled for synthetic row: {label}")

            def capture_detail(tries=50):
                try:
                    detail = find_named(root, "attempt_detail_dialog")
                except LookupError:
                    if not tries:
                        raise
                    root.after(100, capture_detail, tries - 1)
                    return
                capture_tk_window(detail, "synthetic-attempt-detail-closed.png")
                find_named(detail, "detail_toggle").invoke()
                detail.update()
                capture_tk_window(detail, "synthetic-attempt-detail-open.png")
                find_named(detail, "detail_close").invoke()
                root.after(100, open_modal_dialogs)

            def open_modal_dialogs():
                tabs = [{"id": 21, "name": "受付", "rows": 100, "columns": 12}]

                def capture_perm(tries=50):
                    try:
                        dlg = find_named(root, "permissions_dialog")
                    except LookupError:
                        if not tries:
                            raise
                        root.after(100, capture_perm, tries - 1)
                        return
                    capture_tk_window(dlg, "synthetic-permissions-dialog.png")
                    find_named(dlg, "permissions_cancel").invoke()

                root.after(100, capture_perm)
                permissions_dialog(root, book, {}, store=store, cached_tabs=tabs, auto_load_scopes=False)

                def capture_scope(tries=50):
                    try:
                        dlg = find_named(root, "scope_dialog")
                    except LookupError:
                        if not tries:
                            raise
                        root.after(100, capture_scope, tries - 1)
                        return
                    find_named(dlg, "scope_row").insert(0, "42")
                    find_named(dlg, "scope_col_start").insert(0, "2")
                    find_named(dlg, "scope_col_end").insert(0, "4")
                    dlg.update()
                    capture_tk_window(dlg, "synthetic-scope-dialog.png")
                    find_named(dlg, "scope_row").delete(0, "end")
                    find_named(dlg, "scope_col_start").delete(0, "end")
                    find_named(dlg, "scope_col_end").delete(0, "end")
                    find_named(dlg, "scope_cancel").invoke()

                root.after(100, capture_scope)
                edit_scopes_dialog(root, book, {(21, 1, 1, 3)}, set(), cached_tabs=tabs, auto_load=False)

                select_tab(notebook, "tab_permissions")
                root.update()
                editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
                editor.controls["structure"].set("禁止")

                def discard_on_close(dialog):
                    capture_tk_window(dialog, "synthetic-permissions-dirty-close.png")
                    find_named(dialog, "discard").invoke()

                root.after(100, on_dialog, discard_on_close)
                find_named(root, "dashboard_close").invoke()

            root.after(100, capture_detail)
            find_named(root, "attempt_details").invoke()

        root.after(500, dirty_refresh)
        return original_mainloop(root, *args, **kwargs)

    try:
        # The user-guide image shows the normal setup, not this development terminal.
        from spsheet_auto import diagnostics

        with (
            patch.object(diagnostics.protection, "developing", return_value=False),
            patch.object(tk.Wm, "title", test_title),
            patch.object(messagebox, "showinfo", lambda *args, **kwargs: None),
            chdir(temp.name),
            patch.object(access, "home", return_value=Path(temp.name) / "private"),
        ):
            projects.project("合成案件A", create=True)
            run_with_driver(mainloop, lambda: cli.dashboard(store, auto_fetch=False), timeout_ms=45000)
        print("PASS: overview, F5 continue, book switch save, CAS conflict draft, unresolved history, close discard")
    finally:
        store.db.close()
        temp.cleanup()


if __name__ == "__main__":
    probe()
