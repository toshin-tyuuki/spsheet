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
    buttons: dict = field(default_factory=dict)


def build(parent, title, rows=(), *, scroll=False):
    """Lay out the common regions inside *parent*. rows: (text, style) lines for the target card."""
    from tkinter import ttk
    from spsheet_core import review_style as ui

    footer = ttk.Frame(parent)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    ui.divider(parent, side="bottom", pady=(8, 0))
    options = ttk.Frame(parent)
    options.pack(side="bottom", fill="x")
    header = ttk.Frame(parent)
    header.pack(side="top", fill="x")
    ttk.Label(header, text=title, style="Title.TLabel").pack(anchor="w")
    card = ttk.Frame(header, style="Card.TFrame", padding=(12, 10))
    card.pack(fill="x", pady=(10, 12))
    for text, style in rows:
        label = ttk.Label(card, text=text, style=style or "Card.TLabel", wraplength=540)
        label.pack(anchor="w", pady=(2, 0))
        ui.wrap_to(label, card, 28)
    if scroll:
        scroller = ui.ScrollableFrame(parent)
        scroller.pack(side="top", fill="both", expand=True)
        body = scroller.inner
    else:
        body = ttk.Frame(parent)
        body.pack(side="top", fill="both", expand=True)
    return ReviewFrame(header, card, body, options, footer)


def decisions(frame, *, on_decline, on_execute, execute_label, on_reject=None):
    """The same three decisions, in the same places, on every screen."""
    from tkinter import ttk

    buttons = frame.buttons
    buttons["decline"] = ttk.Button(frame.footer, text=DECLINE, command=on_decline)
    buttons["decline"].pack(side="left")
    if on_reject is not None:
        buttons["reject"] = ttk.Button(frame.footer, text=REJECT, command=on_reject)
        buttons["reject"].pack(side="left", padx=(6, 0))
    buttons["execute"] = ttk.Button(frame.footer, text=execute_label, style="Primary.TButton", command=on_execute)
    buttons["execute"].pack(side="right")
    return buttons
