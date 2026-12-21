"""The one layout every confirmation screen uses.

┌ title / case / target ┐
│ body (screen-specific) │
│ ▸ 次回以降の設定 / ＋ AIへのメッセージ │
└ 今回は見送る 却下 ……… 実行 ┘

Only the body differs between screens. The footer is packed first so the decision
buttons stay visible on small or scaled screens.
"""
from dataclasses import dataclass, field


DECLINE = "今回は見送る"
REJECT = "却下"


@dataclass
class ReviewFrame:
    header: object
    card: object
    body: object
    options: object
    footer: object
    toggles: object = None
    buttons: dict = field(default_factory=dict)


def build(parent, title, rows=(), *, scroll=False):
    """Lay out the common regions inside *parent*. rows: (text, style) lines for the target card."""
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    footer = ttk.Frame(parent)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    divider = tk.Frame(parent, height=1, background=ui.LINE)
    divider.pack(side="bottom", fill="x", pady=(8, 0))
    header = ttk.Frame(parent)
    header.pack(side="top", fill="x")
    ttk.Label(header, text=title, style="Title.TLabel").pack(anchor="w")
    card = ttk.Frame(header, style="Card.TFrame", padding=(12, 10))
    card.pack(fill="x", pady=(10, 12))
    for text, style in rows:
        label = ttk.Label(card, text=text, style=style or "Card.TLabel", wraplength=540)
        label.pack(anchor="w", pady=(2, 0))
        ui.wrap_to(label, card, 28)
    # The body is packed before the auxiliary strip with a minimum height, so
    # it keeps its share first; the strip (packed last) takes what remains.
    scroller = None
    body_fitted = {"height": 170}
    if scroll:
        scroller = ui.ScrollableFrame(parent, height=170)
        scroller.pack_propagate(False)
        scroller.pack(side="top", fill="both", expand=True)
        body = scroller.inner
    else:
        body = ttk.Frame(parent, height=170)
        body.pack_propagate(False)
        body.pack(side="top", fill="both", expand=True)
    # Toggle buttons live in their own bar above the footer, outside the
    # auxiliary strip: expanding the strip must never scroll the buttons
    # that close it off-screen, and an empty bar takes no height.
    toggles = ttk.Frame(parent)
    toggles.pack(side="bottom", fill="x")
    # Auxiliary choices (future permissions, AI messages) share one capped,
    # scrollable strip: expanding them must never starve the body above.
    options_box = ui.ScrollableFrame(parent)
    options_box.pack(side="bottom", fill="x")
    options_box.canvas.configure(height=1)
    fitted = {"height": 1}

    def _fit_options(event):
        # Recompute on content changes and on window resizes: the cap depends
        # on the toplevel height (and for scrollable bodies, on spare space
        # above the strip), and a stale canvas height would leave a blank strip
        # or starve the body after closing or shrinking.
        # Content height comes from the scrollable frame's true height, not
        # the inner frame's requested height, which Tk's pack cache keeps
        # at its largest-ever value after a panel is packed away.
        try:
            if not options_box.winfo_exists():
                return
        except tk.TclError:
            return
        top_win = options_box.winfo_toplevel()
        watched = (options_box.inner, top_win, header, toggles)
        if scroller is not None:
            watched = (*watched, scroller.inner)
        if event.widget not in watched:
            return
        if event.widget is options_box.inner:
            content = event.height
        else:
            try:
                content = options_box.content_height()
            except tk.TclError:
                return
        height = top_win.winfo_height()
        base_cap = min(190, max(72, int(height * 0.30) - 90)) if height > 1 else 190
        cap = base_cap
        if scroller is not None:
            try:
                body_content = scroller.content_height()
                header_bottom = header.winfo_y() + header.winfo_height()
                anchor = toggles if toggles.winfo_height() > 1 else divider
                slot_bottom = anchor.winfo_y()
                available = (
                    slot_bottom - header_bottom
                    if header.winfo_height() > 1 and slot_bottom > header_bottom
                    else 0
                )
            except tk.TclError:
                body_content = 0
                available = 0
            if available > 0 and body_content > 0:
                # Keep the scrollable body visible up to its natural height
                # (or a fair share when tight), then let the auxiliary strip
                # grow into any leftover height instead of scrolling.
                if content > 1:
                    min_body = min(body_content, max(128, available - base_cap))
                    body_reserve = min(body_content, max(min_body, available - content))
                else:
                    body_reserve = min(body_content, 170)
                if body_reserve != body_fitted["height"]:
                    body_fitted["height"] = body_reserve
                    scroller.configure(height=body_reserve)
                cap = max(1, available - body_reserve)
        desired = max(1, min(content, cap))
        if desired != fitted["height"]:
            fitted["height"] = desired
            options_box.canvas.configure(height=desired)

    options_box.inner.bind("<Configure>", _fit_options, add="+")
    header.bind("<Configure>", _fit_options, add="+")
    toggles.bind("<Configure>", _fit_options, add="+")
    if scroller is not None:
        scroller.inner.bind("<Configure>", _fit_options, add="+")
    # The toplevel binding outlives this frame when a shell rebuilds its
    # screen in the same Tk interpreter: unbind it as soon as the strip is
    # destroyed, or every later Configure would report a TclError.
    top = options_box.winfo_toplevel()
    fit_id = top.bind("<Configure>", _fit_options, add="+")

    def _unfit_options(event):
        if event.widget is options_box:
            try:
                top.unbind("<Configure>", fit_id)
            except tk.TclError:
                pass

    options_box.bind("<Destroy>", _unfit_options, add="+")
    options = options_box.inner
    return ReviewFrame(header, card, body, options, footer, toggles)


def reason_block(parent, text, *, heading="AIからの依頼（理由）", badge="",
                 collapsed_lines=3, max_lines=8, badge_style="WarnStrong.TLabel"):
    """Independent, collapsible AI reason panel placed directly under the target card."""
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    box = ttk.Frame(parent, style="Card.TFrame", padding=(10, 4))
    head = ttk.Frame(box, style="CardRow.TFrame")
    head.pack(fill="x")
    ttk.Label(head, text=heading, style="CardHint.TLabel").pack(side="left")
    if badge:
        ttk.Label(head, text=badge, style=badge_style, padding=(6, 0)).pack(side="left", padx=(6, 0))
    body = ttk.Frame(box, style="CardRow.TFrame")
    body.pack(fill="x", pady=(1, 0))
    reason_text = tk.Text(body, height=collapsed_lines, wrap="word", background=ui.SUBTLE, foreground=ui.INK,
                          font="TkTextFont", relief="flat", highlightthickness=0, borderwidth=0,
                          padx=0, pady=0)
    reason_text.insert("1.0", text)
    reason_text.configure(state="disabled")
    reason_text.pack(side="left", fill="x", expand=True)
    ui.scroll_when_needed(reason_text)
    toggle = ttk.Button(head, text="全文を表示", style="Compact.TButton")
    state = {"expanded": False}

    def display_lines():
        # Count to "end" (not "end-1c"): Tk counts display-line wraps between
        # the two indices, so "end-1c" undercounts by one line.
        return reason_text.count("1.0", "end", "displaylines", return_ints=True) or 1

    def sync_height(*_event):
        if not reason_text.winfo_exists() or reason_text.winfo_width() <= 1:
            return
        lines = display_lines()
        if state["expanded"]:
            target = min(max(lines, collapsed_lines), max_lines)
            if int(reason_text.cget("height")) != target:
                reason_text.configure(height=target)
            if not toggle.winfo_manager():
                toggle.pack(side="right", padx=(6, 0))
            toggle.configure(text="折りたたむ")
            return
        target = min(lines, collapsed_lines)
        if int(reason_text.cget("height")) != target:
            reason_text.configure(height=target)
        if lines > collapsed_lines:
            if not toggle.winfo_manager():
                toggle.pack(side="right", padx=(6, 0))
            toggle.configure(text="全文を表示")
        elif toggle.winfo_manager():
            toggle.pack_forget()

    def toggle_reason():
        state["expanded"] = not state["expanded"]
        sync_height()

    toggle.configure(command=toggle_reason)
    reason_text.bind("<Configure>", sync_height, add="+")
    box.winfo_toplevel().after_idle(sync_height)
    return box, reason_text, toggle


def decision_effects(reject_label=None, reject_effect=None):
    """What the stop buttons do, so nobody has to predict how long or how far they apply."""
    text = f"「{DECLINE}」は今回だけ止め，次に依頼されればまた確認します．"
    if reject_label:
        text += f"「{reject_label}」は{reject_effect or '管理画面で解除するまで止め続けます．'}"
    return text


def decisions(frame, *, on_decline, on_execute, execute_label, on_reject=None, reject_label=REJECT,
              reject_effect=None):
    """The same three decisions, in the same places, on every screen."""
    from tkinter import ttk
    from spsheet_core import review_style as ui

    buttons = frame.buttons
    # Stable widget names: callers and tests identify the operation itself,
    # never its (count- and backup-dependent) label text.
    buttons["decline"] = ttk.Button(frame.footer, name="decline", text=DECLINE, command=on_decline)
    buttons["decline"].pack(side="left")
    if on_reject is not None:
        buttons["reject"] = ttk.Button(frame.footer, name="reject", text=reject_label, command=on_reject)
        buttons["reject"].pack(side="left", padx=(6, 0))
    buttons["execute"] = ttk.Button(frame.footer, name="execute", text=execute_label,
                                   style="Primary.TButton", command=on_execute)
    buttons["execute"].pack(side="right")
    effects = ttk.Label(frame.footer, name="decision_effects", style="Hint.TLabel", wraplength=640,
                        text=decision_effects(reject_label if on_reject is not None else None, reject_effect))
    ui.wrap_to(effects, frame.footer, 8)
    top = frame.footer.winfo_toplevel()

    def fit_effects(event=None):
        # On very short windows the content and the buttons need every line.
        if event is not None and event.widget is not top:
            return
        try:
            short = 1 < top.winfo_height() < 560
            shown = bool(effects.winfo_manager())
        except Exception:
            return
        if short and shown:
            effects.pack_forget()
        elif not short and not shown:
            # Packed before the buttons so it takes the full width under them.
            effects.pack(side="bottom", fill="x", anchor="w", pady=(4, 0), before=buttons["decline"])

    fit_effects()
    fit_id = top.bind("<Configure>", fit_effects, add="+")
    effects.bind("<Destroy>", lambda e: top.unbind("<Configure>", fit_id) if e.widget is effects and top.winfo_exists() else None)
    return buttons
