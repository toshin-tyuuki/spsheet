"""Shared display boundary for tests which need real Tk widgets."""
import os
import unittest


def tk_root():
    if os.environ.get("SPSHEET_SKIP_GUI_TESTS"):
        raise unittest.SkipTest("GUI disabled")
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
