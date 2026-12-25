"""Shared typography, colours, scrollable containers and step indicator for spsheet windows."""

import ctypes
import gc
import queue
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

INK = "#182926"
MUTED = "#465955"
LINE = "#c2cfca"
BORDER = "#627a72"
FOCUS = "#174bbd"
PAPER = "#ffffff"
SUBTLE = "#f3f6f5"
BLUE = "#005b50"
TINT = "#d9f1e9"
DISABLED_BG = "#f7f9f8"
DISABLED_BORDER = "#dde5e2"
DISABLED_FG = "#5f6e69"

WARN_BG = "#fff1d9"
WARN_FG = "#783c08"
WARN_BORDER = "#ecc67d"
STRING_FG = "#783c08"  # string literals in source code, which are not a warning
DANGER_BG = "#fff0f1"
DANGER_FG = "#932535"
DANGER_BORDER = "#e7a4a8"
OK_BG = "#eaf6ef"
OK_FG = "#155845"

CELL_SELECTED_BG = "#e2efff"
CELL_SELECTED_FG = "#15467a"
CELL_DISABLED_BG = "#fafbfc"
CELL_LOADING_BG = "#e8eff1"
CELL_HOVER = "#8393a4"
MATCH_BG = "#fff1a8"
MATCH_BORDER = "#967100"
TARGET_BORDER = "#a54500"

HINT_FONT = "SpsheetHintFont"
HINT_BOLD_FONT = "SpsheetHintBoldFont"
BODY_FONT = "TkDefaultFont"
BOLD_FONT = "SpsheetBoldFont"
SUBTITLE_FONT = "SpsheetSubtitleFont"
TITLE_FONT = "SpsheetTitleFont"
FIXED_FONT = "TkFixedFont"


def new_root():
    """Open the Tk root. On Windows, first ask to be drawn at the real resolution.

    Otherwise Windows draws at 100% and stretches the picture, which blurs the text. The scale is
    that of the primary display; Windows still stretches a window moved to one with another scale.
    """
    if sys.platform == "win32":
        ctypes.windll.user32.SetProcessDPIAware()  # must precede the first window of the process
    # Finalize earlier screens here: collected on a worker thread, each of their variables and images
    # blocks that thread for about a second, and the new screen appears frozen.
    gc.collect()
    return tk.Tk()


def _interpreter_root(widget):
    """Return the Tk interpreter root widget (``"."``), surviving child Toplevel destruction."""
    try:
        return widget.nametowidget(".")
    except AttributeError, KeyError, tk.TclError:
        return widget.winfo_toplevel()


def font_family(widget):
    """Return the resolved UI font family name instead of a Tk named-font string."""
    return tkfont.nametofont("TkDefaultFont", widget).actual("family")


def named_font(widget, name, *, size=10, weight="normal", family=None):
    """Return a named Tk font on *widget*'s interpreter, creating or updating it without GC loss."""
    root = _interpreter_root(widget)
    resolved = family or font_family(root)
    if name in tkfont.names(root):
        font = tkfont.nametofont(name, root)
        font.configure(family=resolved, size=size, weight=weight)
        return name
    cache = getattr(root, "_spsheet_fonts", None)
    if cache is None:
        cache = {}
        root._spsheet_fonts = cache
    font = tkfont.Font(root=root, name=name, family=resolved, size=size, weight=weight)
    cache[name] = font
    return name


def layout_scale(widget):
    """How much larger than at 96 dpi the interface font is drawn (never below 1).

    Xwayland and X11 enlarge fonts through Xft.dpi but leave pixel sizes alone, and ``tk scaling``
    does not report it. Only the width of a drawn character shows the real size.
    """
    root = _interpreter_root(widget)
    scale = root.__dict__.get("_spsheet_scale")
    if scale is None:
        # 72pt is 96px at 96 dpi, and a kanji is one em wide.
        ratio = tkfont.Font(root=root, family=font_family(root), size=72).measure("漢") / 96
        scale = root._spsheet_scale = round(ratio, 2) if ratio >= 1.05 else 1
    return scale


def px(widget, size):
    """Convert a length designed at 96 dpi to pixels that match the drawn font."""
    return round(size * layout_scale(widget))


def _check_images(root):
    """Boxes for unchecked, checked and disabled checkbuttons, sized to the font.

    Neither built-in theme fits: clam marks a checked box with a cross, which reads as "excluded",
    and alt draws the right and bottom edges in a fixed white, which vanish on a white background.
    """
    size, gap = px(root, 15), px(root, 5)
    pen = max(2, size // 7)

    def box(border, fill, tick=None):
        image = tk.PhotoImage(master=root, width=size + gap, height=size)  # the gap stays transparent
        image.put(border, to=(0, 0, size, size))
        image.put(fill, to=(1, 1, size - 1, size - 1))
        if tick:
            for x1, y1, x2, y2 in ((0.2, 0.48, 0.4, 0.68), (0.4, 0.68, 0.74, 0.26)):
                for step in range(size + 1):
                    x = round((x1 + (x2 - x1) * step / size) * size)
                    y = round((y1 + (y2 - y1) * step / size) * size)
                    image.put(tick, to=(x, y, x + pen, y + pen))
        return image

    return (
        box(BORDER, PAPER),
        box(BLUE, BLUE, PAPER),
        box(LINE, SUBTLE),
        box(LINE, LINE, PAPER),
    )


def configure(root):
    if aqua(root):
        # Without this, Command-Q exits at once, even while a change is being applied.
        # A Tcl proc, because a Python callback would keep the interpreter alive.
        root.tk.eval(
            "proc ::tk::mac::Quit {} {"
            " set close [wm protocol . WM_DELETE_WINDOW];"
            ' if {$close eq ""} {destroy .} else {uplevel #0 $close} }'
        )
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    families = set(tkfont.families(root))
    base = tkfont.nametofont("TkDefaultFont", root)
    preferred = ("Yu Gothic UI", "Hiragino Sans", "Noto Sans CJK JP", "Meiryo UI")
    if sys.platform == "win32" and root.winfo_fpixels("1i") > 100:
        # Yu Gothic UI looks thin at high DPI; at 96 dpi the bold of this one is smeared instead.
        preferred = ("Noto Sans JP Medium", *preferred)
    family = next((f for f in preferred if f in families), base.actual("family"))
    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
        tkfont.nametofont(name, root).configure(family=family, size=10)
    fixed = tkfont.nametofont("TkFixedFont", root)
    fixed.configure(
        family=next(
            (f for f in ("Cascadia Mono", "Consolas", "Noto Sans Mono CJK JP") if f in families), fixed.actual("family")
        ),
        size=10,
    )
    hint_font = named_font(root, HINT_FONT, size=9, family=family)
    hint_bold_font = named_font(root, HINT_BOLD_FONT, size=9, weight="bold", family=family)
    bold_font = named_font(root, BOLD_FONT, size=10, weight="bold", family=family)
    subtitle_font = named_font(root, SUBTITLE_FONT, size=12, weight="bold", family=family)
    title_font = named_font(root, TITLE_FONT, size=16, weight="bold", family=family)

    root.option_add("*TCombobox*Listbox.font", BODY_FONT)
    root.configure(background=PAPER)
    style.configure(
        ".",
        background=PAPER,
        foreground=INK,
        font=BODY_FONT,
        bordercolor=LINE,
        lightcolor=PAPER,
        darkcolor=PAPER,
        focuscolor=FOCUS,
        focusthickness=2,
    )
    style.configure("TFrame", background=PAPER)
    style.configure("Card.TFrame", background=SUBTLE, relief="solid", borderwidth=1, bordercolor=LINE)
    style.configure("CardRow.TFrame", background=SUBTLE, relief="flat", borderwidth=0)
    style.configure("Warn.TFrame", background=WARN_BG, relief="solid", borderwidth=1, bordercolor=WARN_BORDER)
    style.configure("Danger.TFrame", background=DANGER_BG, relief="solid", borderwidth=1, bordercolor=DANGER_BORDER)

    style.configure("TLabelframe", background=PAPER, bordercolor=LINE, relief="solid", borderwidth=1)
    style.configure("TLabelframe.Label", background=PAPER, foreground=INK, font=bold_font)

    style.configure("Hint.TLabel", foreground=MUTED, font=hint_font)
    style.configure("Status.TLabel", foreground=MUTED, font=hint_font)
    style.configure("Strong.TLabel", font=bold_font)
    style.configure("Subtitle.TLabel", font=subtitle_font)
    style.configure("Title.TLabel", font=title_font)
    style.configure("Step.TLabel", foreground=MUTED, font=BODY_FONT)
    style.configure("Current.Step.TLabel", foreground=BLUE, font=bold_font)
    style.configure("Proposal.TLabel", foreground=BLUE, font=bold_font)
    style.configure("Card.TLabel", background=SUBTLE, foreground=INK, font=BODY_FONT)
    style.configure("CardStrong.TLabel", background=SUBTLE, foreground=INK, font=bold_font)
    style.configure("CardHint.TLabel", background=SUBTLE, foreground=MUTED, font=hint_font)
    style.configure("Warn.TLabel", background=WARN_BG, foreground=WARN_FG, font=hint_font)
    style.configure("WarnStrong.TLabel", background=WARN_BG, foreground=WARN_FG, font=bold_font)
    style.configure("DangerStrong.TLabel", background=DANGER_BG, foreground=DANGER_FG, font=bold_font)
    style.configure("Ok.TLabel", background=OK_BG, foreground=OK_FG, font=hint_font)
    style.configure("ExpiryWarn.TLabel", foreground=WARN_FG, font=hint_bold_font)

    style.configure("TRadiobutton", background=PAPER, foreground=INK, padding=(2, 2))
    style.configure("TCheckbutton", background=PAPER, foreground=INK, padding=(2, 2))
    interpreter = _interpreter_root(root)
    if "_spsheet_check_images" not in interpreter.__dict__:
        # Tk forgets an image without a Python reference, and an element is created once per interpreter.
        off, on, disabled, disabled_on = interpreter._spsheet_check_images = _check_images(interpreter)
        style.element_create(
            "Check.indicator",
            "image",
            off,
            ("disabled", "selected", disabled_on),
            ("disabled", disabled),
            ("selected", on),
        )
    style.layout(
        "TCheckbutton",
        [
            (
                "Checkbutton.padding",
                {
                    "sticky": "nswe",
                    "children": [
                        ("Check.indicator", {"side": "left", "sticky": ""}),
                        (
                            "Checkbutton.focus",
                            {
                                "side": "left",
                                "sticky": "w",
                                "children": [("Checkbutton.label", {"sticky": "nswe"})],
                            },
                        ),
                    ],
                },
            )
        ],
    )
    style.configure("Card.TRadiobutton", background=SUBTLE, foreground=INK, padding=(2, 2))
    style.configure("Card.TCheckbutton", background=SUBTLE, foreground=INK, padding=(2, 2))
    style.configure("Danger.TCheckbutton", background=DANGER_BG, foreground=DANGER_FG, font=bold_font, padding=(2, 2))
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
        style.configure(
            name,
            background=bg,
            foreground=fg,
            relief="solid",
            borderwidth=1,
            padding=(7, 5) if compact else (12, 6),
            width=0,
            bordercolor=LINE,
            lightcolor=bg,
            darkcolor=bg,
            font=bold_font if name in ("Primary.TButton", "Danger.TButton") else BODY_FONT,
        )
        style.map(
            name,
            background=[("disabled", DISABLED_BG), ("pressed", hover), ("active", hover)],
            bordercolor=[("disabled", DISABLED_BORDER)],
            foreground=[("disabled", DISABLED_FG)],
            focuscolor=[("focus", PAPER if name == "Primary.TButton" else FOCUS)],
        )

    for name, pad in (("TMenubutton", (12, 6)), ("Compact.TMenubutton", (7, 5))):
        style.configure(
            name,
            background=SUBTLE,
            foreground=INK,
            relief="solid",
            borderwidth=1,
            padding=pad,
            width=0,
            bordercolor=LINE,
            lightcolor=SUBTLE,
            darkcolor=SUBTLE,
            arrowcolor=MUTED,
            font=BODY_FONT,
        )
        style.map(
            name,
            background=[("disabled", DISABLED_BG), ("pressed", "#e5ebf1"), ("active", "#e5ebf1")],
            bordercolor=[("disabled", DISABLED_BORDER)],
            foreground=[("disabled", DISABLED_FG)],
            arrowcolor=[("disabled", DISABLED_FG)],
            focuscolor=[("focus", FOCUS)],
        )

    for name in ("TEntry", "TCombobox"):
        style.configure(
            name,
            padding=(8, 4),
            borderwidth=1,
            relief="flat",
            arrowsize=px(root, 13),
            fieldbackground=PAPER,
            bordercolor=BORDER,
            arrowcolor=MUTED,
        )
        style.map(
            name,
            fieldbackground=[("readonly", PAPER)],
            background=[("readonly", SUBTLE)],
            bordercolor=[("focus", FOCUS), ("active", BORDER)],
        )
    style.configure("Loaded.TEntry", foreground=MUTED, borderwidth=0)
    style.map("Loaded.TEntry", bordercolor=[("readonly", PAPER)])

    for axis in ("Vertical", "Horizontal"):
        name = axis + ".TScrollbar"
        style.layout(
            name,
            [
                (
                    name + ".trough",
                    {"sticky": "nswe", "children": [(name + ".thumb", {"sticky": "nswe", "expand": True})]},
                )
            ],
        )
        style.configure(
            name,
            troughcolor=SUBTLE,
            background="#a2b3ac",
            gripcount=0,
            relief="flat",
            borderwidth=0,
            arrowsize=px(root, 12),
            width=px(root, 10),
            lightcolor="#a2b3ac",
            darkcolor="#a2b3ac",
            bordercolor=SUBTLE,
        )
        style.map(name, background=[("active", BORDER), ("pressed", MUTED)])

    style.configure(
        "Treeview",
        fieldbackground=PAPER,
        background=PAPER,
        borderwidth=0,
        rowheight=max(26, base.metrics("linespace") + 8),
    )
    style.map("Treeview", background=[("selected", TINT)], foreground=[("selected", INK)])
    # Use the grid's blue selection highlight when rows also carry OK_BG pseudonym shading.
    style.map(
        "Confirm.Treeview", background=[("selected", CELL_SELECTED_BG)], foreground=[("selected", CELL_SELECTED_FG)]
    )
    style.configure(
        "Treeview.Heading",
        background=SUBTLE,
        foreground=MUTED,
        relief="flat",
        borderwidth=0,
        padding=(6, 7),
        font=bold_font,
    )

    style.configure("TNotebook", background=PAPER, borderwidth=0)
    style.configure(
        "TNotebook.Tab", background="#edf2f0", foreground=MUTED, padding=(16, 8), borderwidth=0, font=BODY_FONT
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", PAPER), ("active", TINT)],
        foreground=[("selected", BLUE), ("active", INK)],
        font=[("selected", bold_font)],
        padding=[("selected", (16, 8))],  # clam maps a smaller one
    )
    ensure_segmented_style(root)


def ensure_segmented_style(widget):
    """Register the shared Seg.TRadiobutton styles idempotently on the Tk theme.

    The selected option is a pale fill: the solid fill belongs to the screen's one execute button.
    """
    style = ttk.Style(widget)
    hint_font = named_font(widget, HINT_FONT, size=9)
    for name, fg, bg in (("Seg.TRadiobutton", BLUE, TINT), ("Danger.Seg.TRadiobutton", DANGER_FG, DANGER_BG)):
        style.layout(
            name,
            [
                (
                    "Button.border",
                    {
                        "sticky": "nswe",
                        "border": "1",
                        "children": [
                            (
                                "Button.focus",
                                {
                                    "sticky": "nswe",
                                    "children": [
                                        (
                                            "Button.padding",
                                            {
                                                "sticky": "nswe",
                                                "children": [
                                                    ("Radiobutton.label", {"sticky": "nswe"}),
                                                ],
                                            },
                                        ),
                                    ],
                                },
                            ),
                        ],
                    },
                ),
            ],
        )
        style.configure(
            name,
            background=PAPER,
            foreground=MUTED,
            bordercolor=LINE,
            lightcolor=PAPER,
            darkcolor=PAPER,
            relief="solid",
            borderwidth=1,
            padding=(7, 4),
            font=hint_font,
            focuscolor=FOCUS,
        )
        fill = [
            ("disabled", "selected", DISABLED_BORDER),
            ("disabled", DISABLED_BG),
            ("selected", bg),
            ("pressed", bg),
            ("active", SUBTLE),
        ]
        style.map(
            name,
            background=fill,
            lightcolor=fill,
            darkcolor=fill,
            foreground=[
                ("disabled", "selected", MUTED),
                ("disabled", DISABLED_FG),
                ("selected", fg),
                ("active", INK),
            ],
            bordercolor=[
                ("disabled", "selected", MUTED),
                ("disabled", DISABLED_BORDER),
                ("focus", FOCUS),
                ("selected", fg),
                ("active", BORDER),
            ],
            focuscolor=[("focus", FOCUS)],
        )


def segmented_choice(parent, variable, options, *, command=None, danger=(), name=None, padx=None, frame_style=None):
    """Pack mutually exclusive options as always-visible segmented radiobuttons.

    Each entry in *options* is either a value string (used as both label and
    value) or a ``(label, value)`` pair. Returns ``(group, buttons)`` where
    *buttons* maps each value to its ``ttk.Radiobutton``. Values in *danger*
    use the danger colours while selected.
    """
    ensure_segmented_style(parent)
    frame_kwargs = {} if name is None else {"name": name}
    if frame_style is not None:
        frame_kwargs["style"] = frame_style
    group = ttk.Frame(parent, **frame_kwargs)
    buttons: dict[str, ttk.Radiobutton] = {}
    for item in options:
        label, value = item if isinstance(item, tuple) else (item, item)
        kwargs = {
            "text": label,
            "variable": variable,
            "value": value,
            "style": "Danger.Seg.TRadiobutton" if value in danger else "Seg.TRadiobutton",
        }
        if command is not None:
            kwargs["command"] = command
        button = ttk.Radiobutton(group, **kwargs)
        if padx is None:
            button.pack(side="left")
        else:
            button.pack(side="left", padx=padx)
        buttons[value] = button
    return group, buttons


def fit_window(window, width, height, *, min_width=None, min_height=None, measured=False, roomy=False):
    """Clamp initial geometry and minsize to the visible screen so footers stay reachable.

    Sizes are designed at 96 dpi and grow with the font. Pass *measured* for sizes in real pixels.
    *roomy* opens up to a quarter larger, while that stays within 70% of the screen.
    """
    if not measured:
        width, height, min_width, min_height = (
            size and px(window, size) for size in (width, height, min_width, min_height)
        )
    screen_w = max(1, window.winfo_screenwidth() - 24)
    screen_h = max(1, window.winfo_screenheight() - 80)
    if roomy:
        full_h = window.winfo_screenheight()
        full_w = min(window.winfo_screenwidth(), full_h * 16 // 9)  # X11 adds up side-by-side displays
        width = max(width, min(width * 5 // 4, full_w * 7 // 10))
        height = max(height, min(height * 5 // 4, full_h * 7 // 10))
    w = min(width, screen_w)
    h = min(height, screen_h)
    window.geometry(f"{w}x{h}")
    if min_width is not None or min_height is not None:
        mw = min(min_width or w, screen_w)
        mh = min(min_height or h, screen_h)
        window.minsize(mw, mh)


def cancel_after(widget, timer_id):
    """Cancel a pending ``after``/``after_idle`` id; safe when *widget* is already destroyed."""
    if timer_id is None:
        return None
    try:
        widget.after_cancel(timer_id)
    except tk.TclError:
        pass
    return None


def schedule_debounced(widget, current_id, delay_ms, callback):
    """Cancel *current_id* if pending, schedule *callback*, and return the new id.

    A ``delay_ms`` of None schedules through ``after_idle`` instead.
    """
    cancel_after(widget, current_id)
    if delay_ms is None:
        return widget.after_idle(callback)
    return widget.after(delay_ms, callback)


def copy_text(widget, text):
    """Replace the clipboard with *text* on *widget*; return False when Tk refuses."""
    try:
        widget.clipboard_clear()
        widget.clipboard_append(text)
    except tk.TclError:
        return False
    return True


def prepare_modal(dialog):
    """Mark *dialog* transient to its owner's toplevel and apply the shared paper background."""
    dialog.configure(background=PAPER)
    dialog.transient(dialog.master.winfo_toplevel())
    return dialog


def modal_dialog(parent, *, name=None, title=None):
    """Create a transient ``Toplevel`` under *parent*; finish with :func:`activate_modal`."""
    kwargs = {} if name is None else {"name": name}
    dialog = tk.Toplevel(parent, **kwargs)
    dialog.configure(background=PAPER)
    if title is not None:
        dialog.title(title)
    dialog.transient(parent.winfo_toplevel())
    return dialog


def listbox(parent, *, height=None, width=None, selectmode="browse", scroll="y", exportselection=False, **kwargs):
    """Create a themed flat ``tk.Listbox`` with optional auto-hiding scrollbars.

    The caller packs the returned widget into *parent*.
    """
    options = {
        "selectmode": selectmode,
        "exportselection": exportselection,
        "activestyle": "none",
        "background": PAPER,
        "foreground": INK,
        "selectbackground": TINT,
        "selectforeground": BLUE,
        "selectborderwidth": 0,
        "borderwidth": 0,
        "relief": "flat",
        "highlightthickness": 1,
        "highlightbackground": LINE,
        "highlightcolor": BLUE,
        "font": BODY_FONT,
    }
    if height is not None:
        options["height"] = height
    if width is not None:
        options["width"] = width
    options.update(kwargs)
    widget = tk.Listbox(parent, **options)
    if "y" in scroll:
        scroll_when_needed(widget)
    if "x" in scroll:
        scroll_when_needed(widget, "x")
    return widget


def text_box(
    parent,
    *,
    readonly=False,
    mono=False,
    height=None,
    width=None,
    wrap="word",
    scroll="y",
    border=True,
    bg=None,
    padx=8,
    pady=6,
    **kwargs,
):
    """Create a themed flat ``tk.Text`` with optional auto-hiding scrollbars.

    When *readonly* is True the default background switches to ``SUBTLE``.
    Callers insert text before setting ``state="disabled"`` and pack the widget.
    """
    options = {
        "wrap": wrap,
        "font": FIXED_FONT if mono else "TkTextFont",
        "background": (SUBTLE if readonly else PAPER) if bg is None else bg,
        "foreground": INK,
        "relief": "flat",
        "borderwidth": 0,
        "highlightthickness": 1 if border else 0,
        "highlightbackground": LINE,
        "highlightcolor": BLUE,
        "padx": padx,
        "pady": pady,
    }
    if height is not None:
        options["height"] = height
    if width is not None:
        options["width"] = width
    options.update(kwargs)
    widget = tk.Text(parent, **options)
    if "y" in scroll:
        scroll_when_needed(widget)
    if "x" in scroll:
        scroll_when_needed(widget, "x")
    return widget


def activate_modal(dialog, *, on_escape=None, guard_modal_child=False, focus=None, focus_force=False):
    """Bind Escape on *dialog*, grab it, and optionally focus *focus*.

    With *guard_modal_child*, Escape is ignored while a modal child of
    *dialog* is open, so the child keeps the keypress and closes itself.
    """
    if on_escape is not None:

        def escape_handler(event=None):
            if guard_modal_child:
                from spsheet_core.task_shell import modal_child_open

                if modal_child_open(dialog):
                    return None
            return on_escape(event)

        dialog.bind("<Escape>", escape_handler)
    dialog.grab_set()
    if focus is not None:
        if focus_force:
            focus.focus_force()
        else:
            focus.focus_set()
    return dialog


def treeview(
    parent,
    columns,
    *,
    name=None,
    height=None,
    selectmode="browse",
    scroll="yx",
    minwidth=None,
    wrap=False,
    pack_side="left",
):
    """Build a headings Treeview and pack it ``fill="both", expand=True``.

    Each column is ``(key, heading, width[, stretch[, minwidth[, anchor]]])``;
    widths are designed at 96 dpi and grow with the font, and
    an anchor of None leaves Tk's heading default. *scroll* may contain "y"
    and/or "x". With *wrap*, the tree sits in a frame packed into *parent*.
    """
    host = parent
    if wrap:
        host = ttk.Frame(parent)
        host.pack(fill="both", expand=True)
    options = {"show": "headings"}
    if name is not None:
        options["name"] = name
    if height is not None:
        options["height"] = height
    if selectmode is not None:
        options["selectmode"] = selectmode
    tree = ttk.Treeview(host, columns=tuple(spec[0] for spec in columns), **options)
    for spec in columns:
        key, heading, width = spec[:3]
        stretch = spec[3] if len(spec) > 3 else True
        col_minwidth = spec[4] if len(spec) > 4 else minwidth
        anchor = spec[5] if len(spec) > 5 else "w"
        tree.heading(key, text=heading, **({} if anchor is None else {"anchor": anchor}))
        column_kwargs = {"width": px(tree, width), "stretch": stretch}
        if col_minwidth is not None:
            column_kwargs["minwidth"] = px(tree, col_minwidth)
        tree.column(key, **column_kwargs)
    if "y" in scroll:
        scroll_when_needed(tree)
    if "x" in scroll:
        scroll_when_needed(tree, "x")
    tree.pack(side=pack_side, fill="both", expand=True)
    return tree


def button_row(parent, buttons, **pack):
    """Pack a row frame into *parent* and its buttons in spec order.

    Each spec is a dict with ``text`` and ``command`` plus optional ``key``
    (also the widget name), ``style`` and ``pack`` (a dict of pack options).
    Returns ``(row, buttons_by_key)``. Buttons packed ``side="right"`` appear
    right-to-left in spec order, exactly as hand-packed buttons would.
    """
    row = ttk.Frame(parent)
    row.pack(**pack)
    made = {}
    for spec in buttons:
        kwargs = {"text": spec["text"], "command": spec["command"]}
        if spec.get("style") is not None:
            kwargs["style"] = spec["style"]
        if spec.get("key") is not None:
            kwargs["name"] = spec["key"]
        button = ttk.Button(row, **kwargs)
        button.pack(**spec.get("pack", {}))
        if spec.get("key") is not None:
            made[spec["key"]] = button
    return row, made


def wrap_to(widget, parent, margin=36):
    """Wrap a label to its container's width, so narrow windows do not clip text."""
    parent.bind("<Configure>", lambda event: widget.configure(wraplength=max(160, event.width - margin)), add="+")


def tooltip(widget, text, *, delay_ms=500):
    """Show *text* (a string or a callable returning one) near *widget* on hover or keyboard focus.

    Details that a person only sometimes needs go here instead of on the screen.
    """
    state = {"after": None, "tip": None}

    def hide(_event=None):
        if state["after"] is not None:
            cancel_after(widget, state["after"])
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
        from spsheet_core import task_shell

        tip = tk.Toplevel(widget)
        tip.wm_overrideredirect(True)
        task_shell.mark_modeless(tip)
        tip_font = named_font(tip, HINT_FONT, size=9)
        tk.Label(
            tip,
            text=content,
            justify="left",
            background=SUBTLE,
            foreground=INK,
            relief="solid",
            borderwidth=1,
            font=tip_font,
            wraplength=px(tip, 420),
            padx=8,
            pady=6,
        ).pack()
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

    for sequence, handler in (
        ("<Enter>", schedule),
        ("<FocusIn>", schedule),
        ("<Leave>", hide),
        ("<FocusOut>", hide),
        ("<Escape>", hide),
        ("<ButtonPress>", hide),
        ("<Destroy>", hide),
    ):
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
        ttk.Label(
            part, text=f"{i}　{name}", anchor="center", style="Current.Step.TLabel" if active else "Step.TLabel"
        ).pack(fill="x", pady=(0, 8))
        tk.Frame(part, height=2, background=BLUE if active else LINE).pack(fill="x")


def scroll_when_needed(widget, axis="y", *, padx=None):
    """Place the scrollbar before the packed widget only while content overflows."""
    vertical = axis == "y"
    scrollbar = ttk.Scrollbar(
        widget.master,
        orient="vertical" if vertical else "horizontal",
        command=widget.yview if vertical else widget.xview,
    )

    def update(first, last):
        if float(first) <= 0 and float(last) >= 1:
            scrollbar.pack_forget()
        elif not scrollbar.winfo_manager():
            options = {} if padx is None else {"padx": padx}
            scrollbar.pack(before=widget, side="right" if vertical else "bottom", fill=axis, **options)
        scrollbar.set(first, last)

    widget.configure(**{axis + "scrollcommand": update})
    return scrollbar


def aqua(widget):
    return widget.tk.call("tk", "windowingsystem") == "aqua"


def shortcut_pressed(widget, event):
    # Tk Aqua uses Mod1 for Command. On X11 Mod1 is usually Alt.
    return bool(getattr(event, "state", 0) & (0xC if aqua(widget) else 0x4))


_VIRTUAL = {"undo": "<<Undo>>", "redo": "<<Redo>>", "select_all": "<<SelectAll>>", "toggle": "<<ToggleSelection>>"}
_KEYS = {
    "undo": "z",
    "redo": "y",
    "select_all": "a",
    "toggle": "Button-1",
    "find": "f",
    "confirm": "Return",
    "approve": "Shift-A",
}


def _shortcuts(widget, action):
    """Preferred shortcut first, followed by compatibility bindings."""
    key = _KEYS[action]
    chords = ["Control-" + key]
    if aqua(widget):
        chords.insert(0, "Command-" + ("Shift-Z" if action == "redo" else key))
        if action == "toggle":
            chords.pop()  # Control-click is the secondary click
    elif action == "redo" and widget.tk.call("tk", "windowingsystem") != "win32":
        chords.insert(0, "Control-Shift-Z")
    if action == "approve":
        chords.append("Alt-a")
    for chord in chords.copy():
        modifiers, _, key = chord.rpartition("-")
        if key.isalpha() and len(key) == 1:  # Caps Lock swaps the case of the keysym
            chords.append(f"{modifiers}-Lock-{key.swapcase()}")
    return chords


def bind_shortcut(widget, action, callback):
    bindings = {}
    native = set()
    if virtual := _VIRTUAL.get(action):
        bindings[virtual] = widget.bind(virtual, callback)
        native = {seq.replace("-Key-", "-") for seq in widget.event_info(virtual)}
    for chord in _shortcuts(widget, action):
        sequence = f"<{chord}>"
        # X11 spells Shift+Z as an uppercase keysym in <<Redo>>.
        if sequence in native or (chord == "Control-Shift-Z" and "<Control-Z>" in native):
            continue
        bindings[sequence] = widget.bind(sequence, callback)
    return bindings


def shortcut_label(widget, text):
    def label(action):
        chord = _shortcuts(widget, action)[0].removesuffix("-Button-1")
        return "+".join(
            {"Command": "⌘", "Return": "Enter", "Control": "Ctrl"}.get(key, key.upper() if len(key) == 1 else key)
            for key in chord.split("-")
        )

    return text.format(**{action: label(action) for action in _KEYS if "{" + action + "}" in text})


TOUCHPAD_STEP = 80  # pixels of finger travel that count as one wheel step


def bind_wheel(widget, vertical, horizontal=None):
    legacy = widget.tk.call("tk", "windowingsystem") == "x11" and tk.TkVersion < 9
    for event in ("Button-4", "Button-5") if legacy else ("MouseWheel",):
        widget.bind(f"<{event}>", vertical, add="+")
        if horizontal:
            widget.bind(f"<Shift-{event}>", horizontal, add="+")
    if tk.TkVersion < 9:
        return
    travel = [0, 0]

    def touchpad(event):
        # Tk packs both signed 16-bit distances into one delta.
        packed = event.delta
        for axis, (handler, distance) in enumerate(((horizontal, packed >> 16), (vertical, packed))):
            travel[axis] += ((distance & 0xFFFF) ^ 0x8000) - 0x8000
            steps = int(travel[axis] / TOUCHPAD_STEP)
            travel[axis] -= steps * TOUCHPAD_STEP
            event.delta = steps
            for _ in range(abs(steps) if handler else 0):
                handler(event)
        return "break"

    widget.bind("<TouchpadScroll>", touchpad, add="+")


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
                    if child.winfo_class() in ("Frame", "TFrame", "Labelframe", "TLabelframe") and not isinstance(
                        child, ScrollableFrame
                    ):
                        containers.append(child)

            collect(self.inner)
            containers.append(self.inner)
            cache = {}
            for widget in containers:
                if not widget.winfo_exists():
                    continue
                try:
                    specified = int(widget.cget("height") or 0)
                except tk.TclError, ValueError:
                    continue
                true_height = self._content_height(widget, cache)
                if specified:
                    if true_height > specified:
                        widget.configure(height=0)
                elif true_height < widget.winfo_reqheight():
                    widget.configure(height=max(1, true_height))
                    for child in widget.winfo_children():
                        if not child.winfo_manager():
                            self._mapped_pack.pop(str(child), None)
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
                        extra = (
                            pady[0] + pady[1] if isinstance(pady, (tuple, list)) else 2 * int(pady or 0)
                        ) + 2 * int(info.get("ipady", 0) or 0)
                except tk.TclError, ValueError:
                    continue
                inst._mapped_pack[str(event.widget)] = (manager, extra)
                ancestor = getattr(event.widget, "master", None)
                while ancestor is not None:
                    try:
                        if (
                            ancestor.winfo_class() in ("Frame", "TFrame", "Labelframe", "TLabelframe")
                            and not isinstance(ancestor, ScrollableFrame)
                            and int(ancestor.cget("height") or 0)
                        ):
                            ancestor.configure(height=0)
                    except tk.TclError, ValueError:
                        pass
                    if ancestor is inst.inner:
                        break
                    ancestor = getattr(ancestor, "master", None)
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
        except tk.TclError, ValueError, ZeroDivisionError:
            return

    def destroy(self):
        if self in ScrollableFrame._instances:
            ScrollableFrame._instances.remove(self)
        super().destroy()


def divider(parent, **pack):
    line = tk.Frame(parent, height=1, background=LINE)
    line.pack(fill="x", **pack)
    return line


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
                cancel_after(self.root, self.timer)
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
