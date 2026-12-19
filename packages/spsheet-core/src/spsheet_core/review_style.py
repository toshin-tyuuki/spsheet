"""Shared typography, colours, scrollable containers and step indicator for spsheet windows."""

import queue
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont, ttk

INK = "#182926"
MUTED = "#465955"
LINE = "#c2cfca"
BORDER = "#627a72"
FOCUS = "#174bbd"
PAPER = "#ffffff"
SUBTLE = "#f3f6f5"
BLUE = "#005b50"
TINT = "#d9f1e9"

WARN_BG = "#fff1d9"
WARN_FG = "#783c08"
WARN_BORDER = "#ecc67d"
DANGER_BG = "#fff0f1"
DANGER_FG = "#932535"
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
        tkfont.nametofont(name, root).configure(family=family, size=11)
    fixed = tkfont.nametofont("TkFixedFont", root)
    fixed.configure(family=next((f for f in ("Cascadia Mono", "Consolas", "Noto Sans Mono CJK JP")
                                 if f in families), fixed.actual("family")), size=11)
    root.option_add("*TCombobox*Listbox.font", "TkDefaultFont")
    root.configure(background=PAPER)
    style.configure(".", background=PAPER, foreground=INK, font="TkDefaultFont",
                    bordercolor=LINE, lightcolor=PAPER, darkcolor=PAPER, focuscolor=FOCUS, focusthickness=2)
    style.configure("TFrame", background=PAPER)
    style.configure("Card.TFrame", background=SUBTLE, relief="solid", borderwidth=1, bordercolor=LINE)
    style.configure("CardRow.TFrame", background=SUBTLE, relief="flat", borderwidth=0)
    style.configure("Warn.TFrame", background=WARN_BG, relief="solid", borderwidth=1, bordercolor=WARN_BORDER)
    style.configure("Danger.TFrame", background=DANGER_BG, relief="solid", borderwidth=1, bordercolor=DANGER_BORDER)

    style.configure("TLabelframe", background=PAPER, bordercolor=LINE, relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=PAPER, foreground=INK, font=(family, 10, "bold"))

    style.configure("Hint.TLabel", foreground=MUTED, font=(family, 9))
    style.configure("Status.TLabel", foreground=MUTED, font=(family, 9))
    style.configure("Strong.TLabel", font=(family, 10, "bold"))
    style.configure("Subtitle.TLabel", font=(family, 12, "bold"))
    style.configure("Title.TLabel", font=(family, 16, "bold"))
    style.configure("Step.TLabel", foreground=MUTED, font=(family, 10))
    style.configure("Current.Step.TLabel", foreground=BLUE, font=(family, 10, "bold"))
    style.configure("Proposal.TLabel", foreground=BLUE, font=(family, 10, "bold"))
    style.configure("Card.TLabel", background=SUBTLE, foreground=INK, font=(family, 10))
    style.configure("CardStrong.TLabel", background=SUBTLE, foreground=INK, font=(family, 10, "bold"))
    style.configure("CardHint.TLabel", background=SUBTLE, foreground=MUTED, font=(family, 9))
    style.configure("Warn.TLabel", background=WARN_BG, foreground=WARN_FG, font=(family, 9))
    style.configure("WarnStrong.TLabel", background=WARN_BG, foreground=WARN_FG, font=(family, 10, "bold"))
    style.configure("DangerStrong.TLabel", background=DANGER_BG, foreground=DANGER_FG, font=(family, 10, "bold"))
    style.configure("Ok.TLabel", background=OK_BG, foreground=OK_FG, font=(family, 9))
    style.configure("ExpiryWarn.TLabel", foreground=WARN_FG, font=(family, 9, "bold"))

    style.configure("TRadiobutton", background=PAPER, foreground=INK, padding=(2, 2))
    style.configure("TCheckbutton", background=PAPER, foreground=INK, padding=(2, 2),
                    indicatorcolor=PAPER, indicatorforeground=BLUE)
    if "alt" in style.theme_names():
        # clam marks a checked box with a cross, which reads as "excluded". alt draws a check mark.
        try:
            style.element_create("Check.indicator", "from", "alt", "Checkbutton.indicator")
        except tk.TclError:
            pass  # already created for this interpreter
        style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
            ("Check.indicator", {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"})]})]})])
    style.configure("Card.TRadiobutton", background=SUBTLE, foreground=INK, padding=(2, 2))
    style.configure("Card.TCheckbutton", background=SUBTLE, foreground=INK, padding=(2, 2))
    style.configure("Danger.TCheckbutton", background=DANGER_BG, foreground=DANGER_FG,
                    font=(family, 10, "bold"), padding=(2, 2))
    style.map("TRadiobutton", background=[("active", PAPER)])
    style.map("TCheckbutton", background=[("active", PAPER)])
    style.map("Card.TRadiobutton", background=[("active", SUBTLE)])
    style.map("Card.TCheckbutton", background=[("active", SUBTLE)])
    style.map("Danger.TCheckbutton", background=[("active", DANGER_BG)])

    # The only button styles. TButton: every ordinary action. Primary: the screen's one execute
    # action. Soft: adding to the selection. Danger: an action that deletes or clears.
    for name, bg, fg, hover in (
        ("TButton", SUBTLE, INK, "#e5ebf1"),
        ("Primary.TButton", BLUE, PAPER, "#00473f"),
        ("Soft.TButton", TINT, BLUE, "#c2e4d9"),
        ("Danger.TButton", DANGER_BG, DANGER_FG, "#f9d6d6"),
    ):
        # A 1px border keeps every button visible on cards, whose fill matches the button's.
        style.configure(name, background=bg, foreground=fg, relief="solid", borderwidth=1,
                        padding=(12, 6), width=0, bordercolor=LINE, lightcolor=bg, darkcolor=bg,
                        font=(family, 10, "bold" if name in ("Primary.TButton", "Danger.TButton") else "normal"))
        style.map(name, background=[("disabled", "#f7f9f8"), ("pressed", hover), ("active", hover)],
                  bordercolor=[("disabled", "#dde5e2")],
                  foreground=[("disabled", "#98a4a0")],
                  focuscolor=[("focus", PAPER if name == "Primary.TButton" else FOCUS)])

    for name in ("TEntry", "TCombobox"):
        style.configure(name, padding=(8, 4), borderwidth=1, relief="flat", arrowsize=13,
                        fieldbackground=PAPER, bordercolor=BORDER, arrowcolor=MUTED)
        style.map(name, fieldbackground=[("readonly", PAPER)], background=[("readonly", SUBTLE)],
                  bordercolor=[("focus", FOCUS), ("active", BORDER)])
    style.configure("Loaded.TEntry", foreground=MUTED, borderwidth=0)
    style.map("Loaded.TEntry", bordercolor=[("readonly", PAPER)])

    for axis in ("Vertical", "Horizontal"):
        name = axis + ".TScrollbar"
        style.layout(name, [(name + ".trough", {"sticky": "nswe", "children": [
            (name + ".thumb", {"sticky": "nswe", "expand": True})]})])
        style.configure(name, troughcolor=SUBTLE, background="#a2b3ac", gripcount=0,
                        relief="flat", borderwidth=0, arrowsize=12, width=10,
                        lightcolor="#a2b3ac", darkcolor="#a2b3ac", bordercolor=SUBTLE)
        style.map(name, background=[("active", BORDER), ("pressed", MUTED)])

    style.configure("Treeview", fieldbackground=PAPER, background=PAPER, borderwidth=0,
                    rowheight=max(28, base.metrics("linespace") + 8))
    style.map("Treeview", background=[("selected", TINT)], foreground=[("selected", INK)])
    style.configure("Treeview.Heading", background=SUBTLE, foreground=MUTED, relief="flat",
                    borderwidth=0, padding=(6, 7), font=(family, 10, "bold"))

    style.configure("TNotebook", background=PAPER, borderwidth=0)
    style.configure("TNotebook.Tab", background="#edf2f0", foreground=MUTED, padding=(16, 8),
                    borderwidth=0, font=(family, 10))
    style.map("TNotebook.Tab", background=[("selected", PAPER), ("active", TINT)],
              foreground=[("selected", BLUE), ("active", INK)],
              font=[("selected", (family, 10, "bold"))])


def fit_window(window, width, height, *, min_width=None, min_height=None):
    """Clamp initial geometry and minsize to the visible screen so footers stay reachable."""
    screen_w = max(1, window.winfo_screenwidth() - 24)
    screen_h = max(1, window.winfo_screenheight() - 80)
    w = min(width, screen_w)
    h = min(height, screen_h)
    window.geometry(f"{w}x{h}")
    if min_width is not None or min_height is not None:
        mw = min(min_width or w, screen_w)
        mh = min(min_height or h, screen_h)
        window.minsize(mw, mh)


def wrap_to(widget, parent, margin=36):
    """Wrap a label to its container's width, so narrow windows do not clip text."""
    parent.bind("<Configure>", lambda event: widget.configure(wraplength=max(160, event.width - margin)),
                add="+")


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


def scroll_when_needed(widget, axis="y", *, padx=None):
    """Place the scrollbar before the packed widget only while content overflows."""
    vertical = axis == "y"
    scrollbar = ttk.Scrollbar(widget.master, orient="vertical" if vertical else "horizontal",
                              command=widget.yview if vertical else widget.xview)

    def update(first, last):
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.pack_forget()
        elif not scrollbar.winfo_manager():
            options = {} if padx is None else {"padx": padx}
            scrollbar.pack(before=widget, side="right" if vertical else "bottom", fill=axis, **options)
        scrollbar.set(first, last)

    widget.configure(**{axis + "scrollcommand": update})
    return scrollbar


def bind_wheel(widget, handler, *, shift=False):
    prefix = "Shift-" if shift else ""
    legacy = widget.tk.call("tk", "windowingsystem") == "x11" and tk.TkVersion < 9
    for event in ("Button-4", "Button-5") if legacy else ("MouseWheel",):
        widget.bind(f"<{prefix}{event}>", handler, add="+")


def wheel_step(event):
    number = getattr(event, "num", None)
    if number in (4, 5):
        return 1 if number == 5 else -1
    return 1 if event.delta < 0 else -1


class ScrollableFrame(ttk.Frame):
    """Vertically scrollable container whose inner frame tracks the viewport width."""

    _instances: list["ScrollableFrame"] = []

    def __init__(self, parent, *, background=PAPER, **kwargs):
        super().__init__(parent, **kwargs)
        self.canvas = tk.Canvas(self, background=background, highlightthickness=0, borderwidth=0)
        self.scrollbar = scroll_when_needed(self.canvas, padx=(6, 0))
        self.inner = ttk.Frame(self.canvas)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.pack(side="left", fill="both", expand=True)

        self.inner.bind("<Configure>", self._sync_region)
        self.canvas.bind("<Configure>", self._sync_width)
        ScrollableFrame._instances.append(self)
        self.bind("<Destroy>", self._forget_destroyed, add="+")
        top = self.winfo_toplevel()
        if not getattr(top, "_spsheet_scroll_bound", False):
            top._spsheet_scroll_bound = True
            bind_wheel(top, ScrollableFrame._dispatch_wheel)

    def _sync_region(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _sync_width(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)

    def _forget_destroyed(self, event):
        if event.widget is self and self in ScrollableFrame._instances:
            ScrollableFrame._instances.remove(self)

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
            step = wheel_step(event)
            target.canvas.yview_scroll(step * 3, "units")
            return "break"
        return None

    def destroy(self):
        if self in ScrollableFrame._instances:
            ScrollableFrame._instances.remove(self)
        super().destroy()


def divider(parent, **pack):
    tk.Frame(parent, height=1, background=LINE).pack(fill="x", **pack)


class ThreadWorker:
    """Runs blocking network calls off the UI thread and delivers results on it."""

    def __init__(self, root: tk.Misc, interval_ms: int = 40, serialize: bool = True) -> None:
        self.root = root
        self.interval_ms = interval_ms
        self.serialize = serialize
        self.results: queue.Queue = queue.Queue()
        self.lock = threading.Lock()
        self.timer = None
        self.pending = 0
        self.closed = False
        self.root.bind("<Destroy>", self._stop, add="+")

    def _stop(self, event):
        if event.widget is self.root:
            self.closed = True
            if self.timer is not None:
                try:
                    self.root.after_cancel(self.timer)
                except tk.TclError:
                    pass
                self.timer = None

    def _schedule(self):
        if self.pending and self.timer is None and not self.closed:
            self.timer = self.root.after(self.interval_ms, self._poll)

    def submit(self, work, done) -> None:
        if self.closed:
            return

        def run():
            try:
                if self.serialize:
                    with self.lock:
                        result = work()
                else:
                    result = work()
            except Exception as exc:
                self.results.put((done, None, exc))
            else:
                self.results.put((done, result, None))

        threading.Thread(target=run, daemon=True).start()
        self.pending += 1
        self._schedule()

    def _poll(self) -> None:
        self.timer = None
        while not self.closed:
            try:
                done, result, exc = self.results.get_nowait()
            except queue.Empty:
                break
            self.pending -= 1
            try:
                done(result, exc)
            except Exception:
                if not self.closed:
                    self.root.report_callback_exception(*sys.exc_info())
        self._schedule()
