"""Shared display boundary for tests which need real Tk widgets."""
import os
import unittest


def _require_gui():
    if os.environ.get("SPSHEET_SKIP_GUI_TESTS"):
        raise unittest.SkipTest("GUI disabled")
    if os.environ.get("SPSHEET_RUN_GUI_TESTS") != "1" and os.environ.get("SPSHEET_CAPTURE_TK") != "1":
        raise unittest.SkipTest("GUI tests require SPSHEET_RUN_GUI_TESTS=1")


def tk_root():
    _require_gui()
    import tkinter as tk
    try:
        return tk.Tk()
    except tk.TclError as exc:
        if "display" not in str(exc).lower():
            raise
        raise unittest.SkipTest("no display") from exc


def close_on_failure(root, errors, timeout_ms=15000):
    """Destroy a test-driven window when a Tk callback raises or the test overruns.

    Tk only prints callback errors, so a failing scripted step would leave the window open
    and the suite waiting for a person. The caller passes *errors* to raise_first afterwards.
    """
    import tkinter as tk

    def fail(_type, exc, _traceback):
        errors.append(exc)
        try:
            # Destroy alone leaves mainloop running while another hidden Tk window exists.
            root.quit()
            root.destroy()
        except tk.TclError:
            pass

    root.report_callback_exception = fail
    timer = root.after(timeout_ms, fail, TimeoutError, TimeoutError(f"Tk test window still open after {timeout_ms} ms"), None)

    def cancel_timeout(event):
        if event.widget is root:
            root.after_cancel(timer)

    root.bind("<Destroy>", cancel_timeout, add="+")


def raise_first(errors):
    if errors:
        raise errors[0]


def widgets(parent):
    yield parent
    for child in parent.winfo_children():
        yield from widgets(child)


class ImmediateWorker:
    """Runs work synchronously, in place of the UI's ThreadWorker."""

    def submit(self, work, done) -> None:
        try:
            result = work()
        except Exception as exc:
            done(None, exc)
        else:
            done(result, None)


def find_button(parent, text):
    from tkinter import ttk

    for widget in widgets(parent):
        if isinstance(widget, ttk.Button) and widget.cget("text") == text:
            return widget
    raise LookupError(text)


def find_named(parent, name):
    for widget in widgets(parent):
        if widget.winfo_name() == name:
            return widget
    raise LookupError(name)


def select_tab(notebook, name):
    tab = find_named(notebook, name)
    notebook.select(tab)
    return tab


def tree_row(tree, iid):
    return {column: tree.set(iid, column) for column in tree["columns"]}


def tree_find(tree, column, value, *, contains=False):
    for iid in tree.get_children():
        cell = tree.set(iid, column)
        if (value in cell) if contains else (cell == value):
            return iid
    raise LookupError(f"{column}={value!r}")


def pump(root, rounds=2):
    for _ in range(rounds):
        root.update_idletasks()
        root.update()


def wait_until(root, predicate, *, timeout=3.0, interval=0.01):
    import time

    deadline = time.monotonic() + timeout
    while True:
        root.update_idletasks()
        root.update()
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("condition not met")
        time.sleep(interval)


def run_with_driver(driver, action, *, timeout_ms=15000):
    _require_gui()
    import tkinter as tk
    from unittest.mock import patch

    errors = []

    def drive(root, _n=0):
        handler = root.__dict__.get("report_callback_exception")
        close_on_failure(root, errors, timeout_ms)
        if handler is not None:
            root.report_callback_exception = handler
        try:
            return driver(root)
        finally:
            try:
                root.destroy()
            except tk.TclError:
                pass

    with patch.object(tk.Tk, "mainloop", drive):
        result = action()
    raise_first(errors)
    return result
