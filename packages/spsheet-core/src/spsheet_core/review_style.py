"""Shared typography, colours, scrollable containers and step indicator for spsheet windows."""

import tkinter as tk
from tkinter import font as tkfont, ttk

INK = "#1b2939"
MUTED = "#536478"
LINE = "#dce2e8"
PAPER = "#ffffff"
SUBTLE = "#f3f6f8"
BLUE = "#2055a4"
TINT = "#e8f1ff"

WARN_BG = "#fff7e6"
WARN_FG = "#7c4a03"
WARN_BORDER = "#ecc67d"
DANGER_BG = "#fdecec"
DANGER_FG = "#a4262c"
DANGER_BORDER = "#e7a4a8"
OK_BG = "#eaf6ef"
OK_FG = "#155845"
OK_BORDER = "#a5d4bc"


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
    style.configure("TFrame", background=PAPER)
    style.configure("Card.TFrame", background=SUBTLE, relief="solid", borderwidth=1, bordercolor=LINE)
    style.configure("CardRow.TFrame", background=SUBTLE, relief="flat", borderwidth=0)
    style.configure("Warn.TFrame", background=WARN_BG, relief="solid", borderwidth=1, bordercolor=WARN_BORDER)
    style.configure("Danger.TFrame", background=DANGER_BG, relief="solid", borderwidth=1, bordercolor=DANGER_BORDER)
    style.configure("Ok.TFrame", background=OK_BG, relief="solid", borderwidth=1, bordercolor=OK_BORDER)

    style.configure("TLabelframe", background=PAPER, bordercolor=LINE, relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=PAPER, foreground=INK, font=(family, 10, "bold"))

    style.configure("Hint.TLabel", foreground=MUTED, font=(family, 9))
    style.configure("Status.TLabel", foreground=MUTED, font=(family, 9))
    style.configure("Strong.TLabel", font=(family, 10, "bold"))
    style.configure("Subtitle.TLabel", font=(family, 11, "bold"))
    style.configure("Title.TLabel", font=(family, 14, "bold"))
    style.configure("Step.TLabel", foreground=MUTED, font=(family, 10))
    style.configure("Current.Step.TLabel", foreground=BLUE, font=(family, 10, "bold"))
    style.configure("Proposal.TLabel", foreground=BLUE, font=(family, 10, "bold"))
    style.configure("Card.TLabel", background=SUBTLE, foreground=INK, font=(family, 10))
    style.configure("CardStrong.TLabel", background=SUBTLE, foreground=INK, font=(family, 10, "bold"))
    style.configure("CardHint.TLabel", background=SUBTLE, foreground=MUTED, font=(family, 9))
    style.configure("Warn.TLabel", background=WARN_BG, foreground=WARN_FG, font=(family, 9))
    style.configure("WarnStrong.TLabel", background=WARN_BG, foreground=WARN_FG, font=(family, 10, "bold"))
    style.configure("Danger.TLabel", background=DANGER_BG, foreground=DANGER_FG, font=(family, 9))
    style.configure("DangerStrong.TLabel", background=DANGER_BG, foreground=DANGER_FG, font=(family, 10, "bold"))
    style.configure("Ok.TLabel", background=OK_BG, foreground=OK_FG, font=(family, 9))

    style.configure("TRadiobutton", background=PAPER, foreground=INK, padding=(2, 2))
    style.configure("TCheckbutton", background=PAPER, foreground=INK, padding=(2, 2))
    style.configure("Card.TRadiobutton", background=SUBTLE, foreground=INK, padding=(2, 2))
    style.configure("Card.TCheckbutton", background=SUBTLE, foreground=INK, padding=(2, 2))
    style.configure("Danger.TCheckbutton", background=DANGER_BG, foreground=DANGER_FG,
                    font=(family, 10, "bold"), padding=(2, 2))
    style.map("TRadiobutton", background=[("active", PAPER)])
    style.map("TCheckbutton", background=[("active", PAPER)])
    style.map("Card.TRadiobutton", background=[("active", SUBTLE)])
    style.map("Card.TCheckbutton", background=[("active", SUBTLE)])
    style.map("Danger.TCheckbutton", background=[("active", DANGER_BG)])

    for name, bg, fg, hover in (
        ("TButton", SUBTLE, INK, "#e5ebf1"),
        ("Plain.TButton", PAPER, MUTED, SUBTLE),
        ("Primary.TButton", BLUE, PAPER, "#153f81"),
        ("Soft.TButton", TINT, BLUE, "#d8e8ff"),
        ("Danger.TButton", DANGER_BG, DANGER_FG, "#f9d6d6"),
    ):
        style.configure(name, background=bg, foreground=fg, relief="flat", borderwidth=0,
                        padding=(10, 5), width=0,
                        font=(family, 10, "bold" if name in ("Primary.TButton", "Danger.TButton") else "normal"))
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

    style.configure("TNotebook", background=PAPER, borderwidth=0)
    style.configure("TNotebook.Tab", background=SUBTLE, foreground=MUTED, padding=(12, 6),
                    borderwidth=0, font=(family, 10))
    style.map("TNotebook.Tab", background=[("selected", PAPER), ("active", TINT)],
              foreground=[("selected", BLUE), ("active", INK)])


def fit_window(window, width, height, *, min_width=None, min_height=None):
    """Clamp initial geometry and minsize to the visible screen so footers stay reachable."""
    screen_w = max(640, window.winfo_screenwidth() - 60)
    screen_h = max(440, window.winfo_screenheight() - 100)
    w = min(width, screen_w)
    h = min(height, screen_h)
    window.geometry(f"{w}x{h}")
    if min_width is not None or min_height is not None:
        mw = min(min_width or w, screen_w)
        mh = min(min_height or h, screen_h)
        window.minsize(mw, mh)


def steps(parent, current, labels=("セルを選択", "保存内容を確認", "結果")):
    bar = ttk.Frame(parent)
    bar.pack(fill="x", pady=(0, 10))
    for i, name in enumerate(labels, 1):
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
    return scrollbar


class ScrollableFrame(ttk.Frame):
    """Vertically scrollable container whose inner frame tracks the viewport width."""

    _instances: list["ScrollableFrame"] = []

    def __init__(self, parent, *, background=PAPER, **kwargs):
        super().__init__(parent, **kwargs)
        self.canvas = tk.Canvas(self, background=background, highlightthickness=0, borderwidth=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.inner = ttk.Frame(self.canvas)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner.bind("<Configure>", self._sync_region)
        self.canvas.bind("<Configure>", self._sync_width)
        ScrollableFrame._instances.append(self)
        top = self.winfo_toplevel()
        if not getattr(top, "_spsheet_scroll_bound", False):
            top._spsheet_scroll_bound = True
            top.bind("<MouseWheel>", ScrollableFrame._dispatch_wheel, add="+")

    def _on_scroll(self, first, last):
        if float(first) <= 0 and float(last) >= 1:
            self.scrollbar.pack_forget()
        elif not self.scrollbar.winfo_manager():
            self.scrollbar.pack(side="right", fill="y")
        self.scrollbar.set(first, last)

    def _sync_region(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _sync_width(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)

    @classmethod
    def _dispatch_wheel(cls, event):
        widget = event.widget
        if isinstance(widget, (ttk.Combobox, tk.Listbox, tk.Text, ttk.Treeview)):
            return None
        # Find the deepest living ScrollableFrame containing the event widget.
        target = None
        for inst in list(cls._instances):
            try:
                if not inst.winfo_exists():
                    cls._instances.remove(inst)
                    continue
            except tk.TclError:
                cls._instances.remove(inst)
                continue
            w = widget
            while w is not None:
                if w is inst:
                    target = inst
                    break
                w = getattr(w, "master", None)
        if target is not None and target.scrollbar.winfo_manager():
            step = 1 if event.delta < 0 else -1
            target.canvas.yview_scroll(step * 3, "units")
            return "break"
        return None

    def destroy(self):
        if self in ScrollableFrame._instances:
            ScrollableFrame._instances.remove(self)
        super().destroy()


def divider(parent, **pack):
    tk.Frame(parent, height=1, background=LINE).pack(fill="x", **pack)
