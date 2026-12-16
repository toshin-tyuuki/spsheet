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


def widgets(parent):
    yield parent
    for child in parent.winfo_children():
        yield from widgets(child)
