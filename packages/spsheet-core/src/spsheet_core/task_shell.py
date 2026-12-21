"""Own the Tk interpreter and pending callbacks for one receiver request."""
from contextlib import suppress


def mark_modeless(window):
    """Mark an auxiliary Toplevel as modeless so Escape still closes its parent."""
    window._spsheet_modeless = True
    return window


def modal_child_open(root):
    """Whether a modal child window of *root* currently owns the keyboard.

    A grab held by any window other than *root*, or any non-modeless toplevel
    in this interpreter (dialogs, message boxes, file dialogs, combobox
    popdowns), means a modal child is open. Modeless auxiliary windows marked
    with :func:`mark_modeless` are skipped, though their own descendants are
    still traversed so a modal dialog over a modeless tool window is caught.
    Widgets are matched by class name so the check also works for test doubles.
    """
    if root is None:
        return False
    try:
        grab = root.grab_current()
    except Exception:
        grab = None
    if grab is not None and grab is not root:
        return True
    pending = [root]
    while pending:
        try:
            children = pending.pop().winfo_children()
        except Exception:
            continue
        for child in children:
            try:
                if child.winfo_class() == "Toplevel" and child.winfo_exists():
                    if not getattr(child, "_spsheet_modeless", False):
                        return True
            except Exception:
                continue
            pending.append(child)
    return False


def selection_differs(initial, current, *, ignored=()):
    """Whether *current* differs from *initial*, ignoring already-settled items."""
    skip = set(ignored)
    if isinstance(initial, (set, frozenset)) or isinstance(current, (set, frozenset)):
        return (set(initial) - skip) != (set(current) - skip)
    return tuple(v for i, v in enumerate(initial) if i not in skip) != tuple(
        v for i, v in enumerate(current) if i not in skip
    )


def unsaved_items(*, selection_changed=False, future_permission=False,
                  feedback_texts=(), feedback_sent=False,
                  input_text="", extras=()):
    """Return ordered labels of user work that closing would discard.

    ``feedback_sent`` is True for paths that commit and send the AI message
    (such as an explicit decline button or a closing rejection), so the
    message itself is not listed as discarded there.
    """
    items = []
    if selection_changed:
        items.append("選択の変更")
    if future_permission:
        items.append("次回以降の設定")
    if not feedback_sent and any(
        bool(text and str(text).strip()) for text in feedback_texts
    ):
        items.append("AIへのメッセージ")
    if input_text and str(input_text).strip():
        items.append("入力した内容")
    for extra in extras:
        if extra and str(extra).strip():
            items.append(str(extra).strip())
    return tuple(items)


def discard_message(items, *, consequence="",
                    cancel_note="キャンセルすると画面に戻り，入力と選択はそのまま残ります．"):
    """Build a single discard confirmation message listing every item at risk."""
    listing = "・".join(items)
    parts = [f"次の内容は保存・送信されずに失われます：{listing}．"]
    if consequence:
        parts.append(consequence)
    parts.append("破棄して閉じますか？")
    if cancel_note:
        parts.append(cancel_note)
    return "\n".join(parts)


def confirm_discard(parent, items, *, title="入力を破棄", consequence="",
                    cancel_note="キャンセルすると画面に戻り，入力と選択はそのまま残ります．",
                    ask=None):
    """Ask once before discarding *items*; default is Cancel. Empty *items* returns True."""
    items = tuple(item for item in items if item and str(item).strip())
    if not items:
        return True
    if ask is None:
        from tkinter import messagebox
        ask = messagebox.askokcancel
    return bool(ask(
        title,
        discard_message(items, consequence=consequence, cancel_note=cancel_note),
        parent=parent,
        default="cancel",
    ))


class TaskReviewShell:
    def __init__(self):
        import tkinter as tk

        from spsheet_core import review_style

        self.root = tk.Tk()
        self._tk = tk
        self._style = review_style
        self._value = None
        self._cancel = lambda: self.finish(1)
        # Optional pre-close hook (Esc / window close): returning False
        # keeps the screen open and the pending cancel does not run.
        self.before_cancel = None
        self.committed = False
        self._cancelling = False

    def bind_window(self, on_cancel, *, before_cancel=None):
        """Attach cancel/escape handling (with modal-child guard) to self.root."""
        self.committed = False
        self._cancelling = False
        self._cancel = on_cancel
        self.before_cancel = before_cancel
        self.root.protocol("WM_DELETE_WINDOW", lambda: self._request_cancel())
        self.root.bind("<Escape>", lambda _event: self._request_escape())

    def mark_committed(self):
        """Mark the request outcome as finalised so closing skips discard prompts."""
        self.committed = True
        self.before_cancel = None

    def screen(self, title, width, height, *, min_width, min_height, heading):
        """Clear the window and lay out the common confirmation frame (see review_frame)."""
        from tkinter import ttk
        from spsheet_core import review_frame

        for child in self.root.winfo_children():
            child.destroy()
        self.bind_window(lambda: self.finish(1))
        self._style.configure(self.root)
        self.root.title(title)
        self._style.fit_window(self.root, width, height, min_width=min_width, min_height=min_height)
        frame = ttk.Frame(self.root, padding=(20, 14))
        frame.pack(fill="both", expand=True)
        return review_frame.build(frame, heading)

    def _modal_child_open(self):
        return modal_child_open(getattr(self, "root", None))

    def _request_escape(self):
        # Esc belongs to the modal child currently open (it cancels
        # itself). Reaching this root binding while a child is open means
        # keyboard focus is still in the parent window; closing here
        # would stack this screen's discard confirmation over the child
        # instead of closing the child first. The window-manager close
        # keeps the unguarded _request_cancel path.
        if self._modal_child_open():
            return
        self._request_cancel()

    def _request_cancel(self):
        if getattr(self, "_cancelling", False):
            return
        self._cancelling = True
        try:
            if (not getattr(self, "committed", False)
                    and self.before_cancel is not None
                    and not self.before_cancel()):
                return
            if self._cancel is not None:
                self._cancel()
        finally:
            self._cancelling = False

    def finish(self, value):
        self._value = value
        self.root.quit()

    def wait(self):
        self.root.mainloop()
        return self._value

    def destroy(self):
        self._cancel = None
        self.before_cancel = None
        # Commands registered by after() must not outlive this request's root.
        with suppress(self._tk.TclError):
            for callback_id in self.root.after_info():
                with suppress(self._tk.TclError):
                    self.root.after_cancel(callback_id)
        with suppress(self._tk.TclError):
            self.root.destroy()
