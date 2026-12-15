from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import messagebox, ttk

from spsheet_auto import cli
from spsheet_core import access
from spsheet_core.permissions import PermissionEditor
from tk_screenshot import capture_tk_window

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = {"spsheet  |  権限と開示の管理": "spsheet-test-permissions-dashboard",
           "未保存の変更": "spsheet-test-permissions-dirty"}
original_title = tk.Wm.title


def test_title(window, value=None):
    if value in WINDOWS:
        value = WINDOWS[value]
    return original_title(window, value)


tk.Wm.title = test_title


def widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets(child)


def capture(window, filename):
    capture_tk_window(window, ROOT / "docs" / "developer" / "screens" / filename)


def probe():
    messagebox.showinfo = lambda *args, **kwargs: None
    temp = tempfile.TemporaryDirectory(prefix="spsheet-manage-ui-")
    dbpath = Path(temp.name) / "history.sqlite"
    store = access.Store(dbpath)
    book = "synthetic-ledger-0123456789"
    store.register_book(book, "合成 経理台帳")
    store.update(book, {"structure": ("許可", 0), "delete": ("禁止", 0)},
                 disclosure="full", auto_disclosure="limited")
    store.log(book, "取得", "構造")
    store.create_attempt(book, "write", request_ref="R-" + "a" * 32,
                         proposal_ref="b" * 64, state="UNKNOWN", selected_count=3,
                         unselected_count=1)
    second = "synthetic-ledger-9876543210"
    store.register_book(second, "合成 入金台帳")
    store.update(second, {"structure": ("確認", 0)})
    original_mainloop = tk.Tk.mainloop
    failures = []

    def mainloop(root, *args, **kwargs):
        def fail_callback(_type, exc, _traceback):
            failures.append(exc)
            root.quit()

        root.report_callback_exception = fail_callback
        root.geometry("1280x800")
        root.update()
        capture(root, "permissions-overview.png")

        def dirty_refresh():
            editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
            editor.controls["structure"].set("禁止")

            def continue_dialog():
                dialog = next(item for item in root.winfo_children()
                              if isinstance(item, tk.Toplevel) and item.title() == "spsheet-test-permissions-dirty")
                capture(dialog, "permissions-dirty-refresh.png")
                next(item for item in widgets(dialog)
                     if isinstance(item, ttk.Button) and item.cget("text") == "続ける").invoke()

            root.after(150, continue_dialog)
            root.event_generate("<F5>")
            root.after(350, save_after_switch)

        def save_after_switch():
            editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
            editor.controls["structure"].set("禁止")
            tree = next(item for item in widgets(root) if isinstance(item, ttk.Treeview)
                        and "target" in item.cget("columns"))

            def save_dialog():
                dialog = next(item for item in root.winfo_children()
                              if isinstance(item, tk.Toplevel) and item.title() == "spsheet-test-permissions-dirty")
                next(item for item in widgets(dialog)
                     if isinstance(item, ttk.Button) and item.cget("text") == "保存").invoke()

            root.after(100, save_dialog)
            tree.selection_set(second)
            tree.event_generate("<<TreeviewSelect>>")
            root.after(350, conflict_save)

        def conflict_save():
            editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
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
            capture(root, "permissions-conflict-draft.png")
            editor.conflict_button.invoke()
            editor.reset_draft()
            notebook = next(item for item in widgets(root) if isinstance(item, ttk.Notebook))
            notebook.select(1)
            root.update()
            if len(store.unresolved_attempts()) != 1:
                raise AssertionError("synthetic unresolved attempt missing from management history")
            capture(root, "permissions-unresolved-history.png")
            history = next(item for item in widgets(root) if isinstance(item, ttk.Treeview)
                           and "reference" in item.cget("columns"))
            history.selection_set(history.get_children()[0])
            root.update()
            next(item for item in widgets(root) if isinstance(item, ttk.Button)
                 and item.cget("text") == "試行状態").invoke()
            notebook.select(0)
            root.update()
            editor = next(item for item in widgets(root) if isinstance(item, PermissionEditor))
            editor.controls["structure"].set("禁止")

            def discard_on_close():
                dialog = next(item for item in root.winfo_children()
                              if isinstance(item, tk.Toplevel) and item.title() == "spsheet-test-permissions-dirty")
                capture(dialog, "permissions-dirty-close.png")
                next(item for item in widgets(dialog)
                     if isinstance(item, ttk.Button) and item.cget("text") == "破棄").invoke()

            root.after(120, discard_on_close)
            next(item for item in widgets(root) if isinstance(item, ttk.Button)
                 and item.cget("text") == "閉じる").invoke()

        root.after(500, dirty_refresh)
        return original_mainloop(root, *args, **kwargs)

    tk.Tk.mainloop = mainloop
    try:
        cli.dashboard(store, auto_fetch=False)
        if failures:
            raise failures[0]
        print("PASS: overview, F5 continue, book switch save, CAS conflict draft, "
              "unresolved history, close discard")
    finally:
        store.db.close()
        temp.cleanup()


if __name__ == "__main__":
    probe()
