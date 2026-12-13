"""Shared typography, colours and step indicator for the cell review windows."""

import tkinter as tk
from tkinter import font as tkfont, ttk

INK = "#1b2939"
MUTED = "#536478"
LINE = "#dce2e8"
PAPER = "#ffffff"
SUBTLE = "#f3f6f8"
BLUE = "#2055a4"
TINT = "#e8f1ff"


def configure(root):
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    families = set(tkfont.families(root))
    base = tkfont.nametofont("TkDefaultFont", root)
    family = next((f for f in ("Yu Gothic UI", "Hiragino Sans", "Noto Sans CJK JP", "Meiryo UI")
                   if f in families), base.actual("family"))
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        tkfont.nametofont(name, root).configure(family=family, size=10)
    root.option_add("*TCombobox*Listbox.font", "TkDefaultFont")
    root.configure(background=PAPER)
    style.configure(".", background=PAPER, foreground=INK, font="TkDefaultFont",
                    bordercolor=LINE, lightcolor=PAPER, darkcolor=PAPER, focuscolor=BLUE)
    style.configure("Hint.TLabel", foreground=MUTED, font=(family, 9))
    style.configure("Status.TLabel", foreground=MUTED, font=(family, 9))
    style.configure("Strong.TLabel", font=(family, 10, "bold"))
    style.configure("Title.TLabel", font=(family, 14, "bold"))
    style.configure("Step.TLabel", foreground=MUTED, font=(family, 10))
    style.configure("Current.Step.TLabel", foreground=BLUE, font=(family, 10, "bold"))
    style.configure("Proposal.TLabel", foreground=BLUE, font=(family, 10, "bold"))
    for name, bg, fg, hover in (
        ("TButton", SUBTLE, INK, "#e5ebf1"),
        ("Plain.TButton", PAPER, MUTED, SUBTLE),
        ("Primary.TButton", BLUE, PAPER, "#153f81"),
        ("Soft.TButton", TINT, BLUE, "#d8e8ff"),
    ):
        style.configure(name, background=bg, foreground=fg, relief="flat", borderwidth=0,
                        padding=(10, 5), width=0, font=(family, 10, "bold" if name == "Primary.TButton" else "normal"))
        style.map(name, background=[("disabled", SUBTLE), ("pressed", hover), ("active", hover)],
                  foreground=[("disabled", "#788493")], focuscolor=[("focus", fg)])
    for name in ("TEntry", "TCombobox"):
        style.configure(name, padding=(6, 4), borderwidth=1, relief="flat", arrowsize=13,
                        fieldbackground=PAPER, bordercolor="#c6d0da", arrowcolor=MUTED)
        style.map(name, fieldbackground=[("readonly", PAPER)], background=[("readonly", SUBTLE)],
                  bordercolor=[("focus", BLUE), ("active", "#91a8c4")])
    style.configure("Loaded.TEntry", foreground=MUTED, borderwidth=0)
    style.map("Loaded.TEntry", bordercolor=[("readonly", PAPER)])
    for axis in ("Vertical", "Horizontal"):
        name = axis + ".TScrollbar"
        style.layout(name, [(name + ".trough", {"sticky": "nswe", "children": [
            (name + ".thumb", {"sticky": "nswe", "expand": True})]})])
        style.configure(name, troughcolor="#f3f5f7", background="#c3ccd6", gripcount=0,
                        relief="flat", borderwidth=0, arrowsize=10, width=10,
                        lightcolor="#c3ccd6", darkcolor="#c3ccd6", bordercolor=SUBTLE)
        style.map(name, background=[("active", "#94a3b4")])
    style.configure("Treeview", fieldbackground=PAPER, background=PAPER, borderwidth=0,
                    rowheight=base.metrics("linespace") + 13)
    style.map("Treeview", background=[("selected", TINT)], foreground=[("selected", INK)])
    style.configure("Treeview.Heading", background=SUBTLE, foreground=MUTED, relief="flat",
                    borderwidth=0, padding=(4, 7), font=(family, 10, "bold"))


def steps(parent, current):
    bar = ttk.Frame(parent)
    bar.pack(fill="x", pady=(0, 10))
    for i, name in enumerate(("セルを選択", "保存内容を確認", "結果"), 1):
        active = i == current
        part = ttk.Frame(bar)
        part.grid(row=0, column=i, sticky="ew")
        bar.columnconfigure(i, weight=1, uniform="step")
        ttk.Label(part, text=f"{i}　{name}", anchor="center",
                  style="Current.Step.TLabel" if active else "Step.TLabel").pack(fill="x", pady=(0, 8))
        tk.Frame(part, height=2, background=BLUE if active else LINE).pack(fill="x")


def scroll_when_needed(widget, axis="y"):
    """Place the scrollbar before the packed widget only while content overflows."""
    vertical = axis == "y"
    scrollbar = ttk.Scrollbar(widget.master, orient="vertical" if vertical else "horizontal",
                              command=widget.yview if vertical else widget.xview)

    def update(first, last):
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.pack_forget()
        elif not scrollbar.winfo_manager():
            scrollbar.pack(before=widget, side="right" if vertical else "bottom", fill=axis)
        scrollbar.set(first, last)

    widget.configure(**{axis + "scrollcommand": update})


def divider(parent, **pack):
    tk.Frame(parent, height=1, background=LINE).pack(fill="x", **pack)
