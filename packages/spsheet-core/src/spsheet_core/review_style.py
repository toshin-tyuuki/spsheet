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
        ("Compact.TButton", SUBTLE, INK, "#e5ebf1"),
        ("Compact.Soft.TButton", TINT, BLUE, "#c2e4d9"),
    ):
        compact = name.startswith("Compact.")
        # A 1px border keeps every button visible on cards, whose fill matches the button's.
        style.configure(name, background=bg, foreground=fg, relief="solid", borderwidth=1,
                        padding=(7, 5) if compact else (12, 6), width=0,
                        bordercolor=LINE, lightcolor=bg, darkcolor=bg,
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
    ensure_segmented_style(root)


def ensure_segmented_style(widget):
    """Register the shared Seg.TRadiobutton style idempotently on the Tk theme."""
    style = ttk.Style(widget)
    family = tkfont.nametofont("TkDefaultFont", widget).actual("family")
    style.layout("Seg.TRadiobutton", [
        ("Button.border", {"sticky": "nswe", "border": "1", "children": [
            ("Button.focus", {"sticky": "nswe", "children": [
                ("Button.padding", {"sticky": "nswe", "children": [
                    ("Radiobutton.label", {"sticky": "nswe"}),
                ]}),
            ]}),
        ]}),
    ])
    style.configure(
        "Seg.TRadiobutton",
        background=PAPER, foreground=MUTED,
        bordercolor=LINE, lightcolor=PAPER, darkcolor=PAPER,
        relief="solid", borderwidth=1, padding=(7, 4),
        font=(family, 9), focuscolor=FOCUS,
    )
    style.map(
        "Seg.TRadiobutton",
        background=[
            ("disabled", "selected", "#54736c"),
            ("disabled", "#f7f9f8"),
            ("selected", "pressed", "#00473f"),
            ("selected", "active", "#00473f"),
            ("selected", BLUE),
            ("pressed", TINT),
            ("active", SUBTLE),
        ],
        foreground=[
            ("disabled", "selected", PAPER),
            ("disabled", "#98a4a0"),
            ("selected", PAPER),
            ("active", INK),
        ],
        bordercolor=[
            ("disabled", "selected", "#54736c"),
            ("disabled", "#dde5e2"),
            ("selected", "focus", FOCUS),
            ("selected", BLUE),
            ("focus", FOCUS),
            ("active", BORDER),
        ],
        lightcolor=[
            ("disabled", "selected", "#54736c"),
            ("disabled", "#f7f9f8"),
            ("selected", "pressed", "#00473f"),
            ("selected", "active", "#00473f"),
            ("selected", BLUE),
            ("pressed", TINT),
            ("active", SUBTLE),
        ],
        darkcolor=[
            ("disabled", "selected", "#54736c"),
            ("disabled", "#f7f9f8"),
            ("selected", "pressed", "#00473f"),
            ("selected", "active", "#00473f"),
            ("selected", BLUE),
            ("pressed", TINT),
            ("active", SUBTLE),
        ],
        focuscolor=[("selected", "focus", PAPER), ("focus", FOCUS)],
    )


def segmented_choice(parent, variable, options, *, command=None, style="Seg.TRadiobutton", name=None):
    """Pack mutually exclusive options as always-visible segmented radiobuttons.

    Each entry in *options* is either a value string (used as both label and
    value) or a ``(label, value)`` pair. Returns ``(group, buttons)`` where
    *buttons* maps each value to its ``ttk.Radiobutton``.
    """
    ensure_segmented_style(parent)
    frame_kwargs = {} if name is None else {"name": name}
    group = ttk.Frame(parent, **frame_kwargs)
    buttons: dict[str, ttk.Radiobutton] = {}
    for item in options:
        label, value = item if isinstance(item, tuple) else (item, item)
        kwargs = {"text": label, "variable": variable, "value": value, "style": style}
        if command is not None:
            kwargs["command"] = command
        button = ttk.Radiobutton(group, **kwargs)
        button.pack(side="left")
        buttons[value] = button
    return group, buttons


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


def tooltip(widget, text, *, delay_ms=500):
    """Show *text* (a string or a callable returning one) near *widget* on hover or keyboard focus.

    Details that a person only sometimes needs go here instead of on the screen.
    """
    state = {"after": None, "tip": None}

    def hide(_event=None):
        if state["after"] is not None:
            try:
                widget.after_cancel(state["after"])
            except tk.TclError:
                pass
            state["after"] = None
        if state["tip"] is not None:
            try:
                state["tip"].destroy()
            except tk.TclError:
                pass
            state["tip"] = None

    def show():
        state["after"] = None
        content = text() if callable(text) else text
        if not content or not widget.winfo_exists():
            return
        tip = tk.Toplevel(widget)
        tip.wm_overrideredirect(True)
        tk.Label(tip, text=content, justify="left", background=SUBTLE, foreground=INK, relief="solid",
                 borderwidth=1, wraplength=420, padx=8, pady=6).pack()
        tip.update_idletasks()
        x = widget.winfo_rootx() + 12
        y = widget.winfo_rooty() + widget.winfo_height() + 4
        # Keep the tip on screen: flip above widgets near the bottom edge, pull back from the right.
        if y + tip.winfo_reqheight() > widget.winfo_screenheight():
            y = widget.winfo_rooty() - tip.winfo_reqheight() - 4
        x = max(0, min(x, widget.winfo_screenwidth() - tip.winfo_reqwidth()))
        tip.wm_geometry(f"+{x}+{max(0, y)}")
        state["tip"] = tip

    def schedule(_event=None):
        hide()
        state["after"] = widget.after(delay_ms, show)

    for sequence, handler in (("<Enter>", schedule), ("<FocusIn>", schedule), ("<Leave>", hide),
                              ("<FocusOut>", hide), ("<ButtonPress>", hide), ("<Destroy>", hide)):
        widget.bind(sequence, handler, add="+")
    return widget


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

        self._mapped_pack = {}
        self.inner.bind("<Configure>", self._sync_region)
        self.canvas.bind("<Configure>", self._sync_width)
        ScrollableFrame._instances.append(self)
        self.bind("<Destroy>", self._forget_destroyed, add="+")
        top = self.winfo_toplevel()
        if not getattr(top, "_spsheet_scroll_bound", False):
            top._spsheet_scroll_bound = True
            bind_wheel(top, ScrollableFrame._dispatch_wheel)
        if not getattr(top, "_spsheet_focus_bound", False):
            top._spsheet_focus_bound = True
            top.bind("<FocusIn>", ScrollableFrame._dispatch_focus, add="+")
        if not getattr(top, "_spsheet_map_bound", False):
            top._spsheet_map_bound = True
            top.bind("<Map>", lambda event: ScrollableFrame._dispatch_mapped(event, True), add="+")
            top.bind("<Unmap>", lambda event: ScrollableFrame._dispatch_mapped(event, False), add="+")
            top.bind("<Destroy>", ScrollableFrame._dispatch_destroy, add="+")

    def _sync_region(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self._sync_height()

    def _sync_width(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)

    def _content_height(self, widget, cache=None):
        """Requested height of *widget* after a packed slave is forgotten.

        Tk's pack requested size does not shrink when a slave is
        ``pack_forget``-ed (grid does), so a container keeps reporting the
        height its forgotten slave used to need. Subtract that stale part:
        for a still-packed slave the difference between its reported and
        true height, and for a forgotten one (remembered when it was
        mapped) its whole contribution. Widgets that were never mapped
        were never counted in the requested height and stay out of it.
        """
        if cache is not None and id(widget) in cache:
            return cache[id(widget)]
        try:
            requested = widget.winfo_reqheight()
        except tk.TclError:
            return 0
        inflation = 0
        for child in widget.winfo_children():
            manager = child.winfo_manager()
            if manager in ("pack", "grid"):
                inflation += max(0, child.winfo_reqheight() - self._content_height(child, cache))
            elif not manager:
                recorded = self._mapped_pack.get(str(child))
                if recorded is not None and recorded[0] == "pack":
                    inflation += child.winfo_reqheight() + recorded[1]
        result = max(0, requested - inflation)
        if cache is not None:
            cache[id(widget)] = result
        return result

    def content_height(self):
        """True height of the scrollable content, unlike ``winfo_reqheight``."""
        return self._content_height(self.inner)

    def _sync_height(self):
        """Apply true content heights to frame containers in the inner frame.

        A container whose packed slave was forgotten keeps its old
        requested height, so pack keeps allocating that much to it and
        the canvas item (which follows the requested height) never
        shrinks. Setting the frame's ``height`` option to its true
        content height releases the stale allocation; when the content
        grows again (a slave is packed back) the option is reset to
        automatic. Leaves and non-frame widgets are left alone.
        """
        try:
            if not self.winfo_exists() or not self.inner.winfo_exists():
                return
            containers = []

            def collect(widget):
                for child in widget.winfo_children():
                    if isinstance(child, tk.Toplevel):
                        continue
                    collect(child)
                    if child.winfo_class() in ("Frame", "TFrame", "Labelframe", "TLabelframe") \
                            and not isinstance(child, ScrollableFrame):
                        containers.append(child)

            collect(self.inner)
            containers.append(self.inner)
            cache = {}
            for widget in containers:
                if not widget.winfo_exists():
                    continue
                try:
                    specified = int(widget.cget("height") or 0)
                except (tk.TclError, ValueError):
                    continue
                true_height = self._content_height(widget, cache)
                if specified:
                    if true_height > specified:
                        widget.configure(height=0)
                elif true_height < widget.winfo_reqheight():
                    widget.configure(height=max(1, true_height))
        except tk.TclError:
            return

    @classmethod
    def _dispatch_mapped(cls, event, mapped):
        for inst in list(cls._instances):
            try:
                if not inst.winfo_exists() or not inst.inner.winfo_exists():
                    continue
            except tk.TclError:
                continue
            owner = False
            current = event.widget
            while current is not None:
                if current is inst.inner:
                    owner = True
                    break
                if isinstance(current, tk.Toplevel):
                    break
                current = getattr(current, "master", None)
            if not owner:
                continue
            if mapped:
                extra = 0
                try:
                    manager = event.widget.winfo_manager()
                    if manager == "pack":
                        info = event.widget.pack_info()
                        pady = info.get("pady", 0)
                        extra = (pady[0] + pady[1] if isinstance(pady, (tuple, list))
                                 else 2 * int(pady or 0)) + 2 * int(info.get("ipady", 0) or 0)
                except (tk.TclError, ValueError):
                    continue
                inst._mapped_pack[str(event.widget)] = (manager, extra)
            inst._sync_height()
            return None

    @classmethod
    def _dispatch_destroy(cls, event):
        path = str(event.widget)
        for inst in list(cls._instances):
            prefix = path + "."
            for known in [p for p in inst._mapped_pack if p == path or p.startswith(prefix)]:
                del inst._mapped_pack[known]
        return None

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

    @classmethod
    def _dispatch_focus(cls, event):
        # Tabbing to a field below the fold must scroll it into view; Tk does
        # not scroll a canvas window item to the focused widget by itself.
        widget = event.widget
        for inst in list(cls._instances):
            try:
                if not inst.winfo_exists():
                    cls._instances.remove(inst)
                    continue
                inside = False
                current = widget
                while current is not None:
                    if current is inst.inner:
                        inside = True
                        break
                    current = getattr(current, "master", None)
            except tk.TclError:
                continue
            if inside:
                inst._ensure_visible(widget)
                return None
        return None

    def _ensure_visible(self, widget):
        try:
            region = self.canvas.bbox("all")
            if not region or region[3] <= 0 or self.canvas.winfo_height() <= 1:
                return
            offset = widget.winfo_rooty() - self.inner.winfo_rooty()
            height = widget.winfo_height()
            viewport = self.canvas.winfo_height()
            first = float(self.canvas.yview()[0])
            top = first * region[3]
            if offset < top + 2 or offset + height > top + viewport - 2:
                self.canvas.yview_moveto(max(0.0, min(1.0, (offset - 4) / region[3])))
        except (tk.TclError, ValueError, ZeroDivisionError):
            return

    def destroy(self):
        if self in ScrollableFrame._instances:
            ScrollableFrame._instances.remove(self)
        super().destroy()


def divider(parent, **pack):
    tk.Frame(parent, height=1, background=LINE).pack(fill="x", **pack)


class ThreadWorker:
    """Runs blocking network calls off the UI thread and delivers results on it.

    With ``serialize=True`` (the default) every submission joins one FIFO
    queue drained by a single worker thread, so work runs and results are
    delivered in submission order. With ``serialize=False`` each submission
    gets its own thread and results arrive in completion order. ``submit``
    is called from the UI thread; after the root is destroyed no further
    work runs and no callback fires.
    """

    def __init__(self, root: tk.Misc, interval_ms: int = 40, serialize: bool = True) -> None:
        self.root = root
        self.interval_ms = interval_ms
        self.serialize = serialize
        self.results: queue.Queue = queue.Queue()
        self.jobs: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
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
            if self.thread is not None:
                self.jobs.put(None)

    def _schedule(self):
        if self.pending and self.timer is None and not self.closed:
            self.timer = self.root.after(self.interval_ms, self._poll)

    def _execute(self, work, done):
        try:
            result = work()
        except Exception as exc:
            self.results.put((done, None, exc))
        else:
            self.results.put((done, result, None))

    def _drain(self):
        while True:
            item = self.jobs.get()
            if item is None or self.closed:
                return
            work, done = item
            self._execute(work, done)

    def submit(self, work, done) -> None:
        if self.closed:
            return
        self.pending += 1
        if self.serialize:
            self.jobs.put((work, done))
            if self.thread is None:
                self.thread = threading.Thread(target=self._drain, daemon=True)
                self.thread.start()
        else:
            threading.Thread(target=self._execute, args=(work, done), daemon=True).start()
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
