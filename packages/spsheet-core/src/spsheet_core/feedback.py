"""Optional, request-local messages explicitly addressed to the requesting AI."""

from contextvars import ContextVar

messages = ContextVar("review_messages", default=None)


def validate(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 501:
        raise ValueError
    seen = set()
    total = 0
    for item in items:
        if type(item) is not dict or item.keys() != {"target", "text"}:
            raise ValueError
        target, text = item["target"], item["text"]
        if (
            type(target) is not int
            or not 0 <= target <= 500
            or target in seen
            or type(text) is not str
            or not text.strip()
            or len(text) > 500
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in text)
        ):
            raise ValueError
        seen.add(target)
        total += len(text)
    if total > 4000:
        raise ValueError


class Feedback:
    def __init__(self, parent, labels=(), *, toggle_parent=None):
        import tkinter as tk
        from tkinter import ttk

        from . import review_style as ui

        self.frame = ttk.Frame(parent)
        self.frame.pack(fill="x")
        self.entries = {}
        self.labels = {0: "依頼全体"}
        self.labels.update(labels if isinstance(labels, dict) else enumerate(labels, 1))
        self._label_keys = list(self.labels)
        host = toggle_parent if toggle_parent is not None else self.frame
        self.toggle = ttk.Button(host, name="feedback", text="＋ AIへのメッセージ", command=self._toggle)
        ui.tooltip(self.toggle, "確定・見送り時にAIへ添えるメモ（1件1行・500文字以内，合計4,000文字以内）．")
        if toggle_parent is not None:
            self.toggle.pack(side="left", padx=(6, 0))
        else:
            self.toggle.pack(anchor="w")
        self.row = ttk.Frame(self.frame)
        self.index = 0
        if len(self.labels) == 2:
            self.target_var = tk.StringVar(self.row, value="0")
            self.selector, self.selector_buttons = ui.segmented_choice(
                self.row,
                self.target_var,
                [(label, str(key)) for key, label in self.labels.items()],
                command=self._select_segmented,
            )
            self.selector.pack(side="left", padx=(0, 6))
        else:
            self.target_var = None
            self.selector_buttons = {}
            self.selector = ttk.Combobox(self.row, state="readonly", width=18, values=list(self.labels.values()))
            self.selector.current(0)
            if len(self.labels) > 2:
                self.selector.pack(side="left", padx=(0, 6))
            else:
                self.target_label = ttk.Label(self.row, text="AIへのメッセージ", style="Hint.TLabel")
                self.target_label.pack(side="left", padx=(0, 6))
            self.selector.bind("<<ComboboxSelected>>", self._select)
        self.entry = ttk.Entry(self.row)
        self.entry.pack(fill="x", expand=True)

    def _remember(self):
        self.entries[self.index] = self.entry.get().strip()

    def _switch_to(self, target):
        self._remember()
        self.index = target
        self.entry.delete(0, "end")
        self.entry.insert(0, self.entries.get(self.index, ""))

    def _select_segmented(self):
        self._switch_to(int(self.target_var.get()))

    def _select(self, _event=None):
        self._switch_to(self._label_keys[self.selector.current()])

    def set_visible(self, visible):
        """Show or hide the entry row, keeping the toggle caption in sync."""
        self._remember()
        if visible:
            if not self.row.winfo_manager():
                self.row.pack(fill="x", pady=4)
            self.toggle.configure(text="− AIへのメッセージ")
            self.entry.focus_set()
        else:
            if self.row.winfo_manager():
                self.row.pack_forget()
            count = sum(bool(v) for v in self.entries.values())
            self.toggle.configure(text="＋ AIへのメッセージ" + (f"（{count}件）" if count else ""))

    def _toggle(self):
        self.set_visible(not bool(self.row.winfo_manager()))

    def _dialog_parent(self):
        """The visible window a message box belongs to.

        The entry row may live in a separate window that has since been
        withdrawn; a dialog parented there would open on a hidden window.
        Fall back to the nearest visible ancestor instead.
        """
        import tkinter as tk

        top = self.frame.winfo_toplevel()
        try:
            if top.winfo_viewable():
                return self.frame
        except tk.TclError:
            return self.frame
        parent = getattr(top, "master", None)
        while parent is not None:
            try:
                if parent.winfo_viewable():
                    return parent
            except tk.TclError:
                pass
            parent = getattr(parent, "master", None)
        return self.frame

    def commit(self):
        from tkinter import messagebox

        self._remember()
        items = [{"target": k, "text": v} for k, v in self.entries.items() if v]
        if items:
            try:
                validate(items)
            except ValueError:
                messagebox.showerror(
                    "AIへのメッセージ",
                    "1件1行・500文字以内，合計4,000文字以内にしてください．\n改行や制御文字は使えません．",
                    parent=self._dialog_parent(),
                )
                return False
        messages.set(items or None)
        return True

    def pending_texts(self):
        """Return non-empty message texts, reflecting the live entry for the active target."""
        values = dict(self.entries)
        values[self.index] = self.entry.get()
        return tuple(v for v in values.values() if v and str(v).strip())

    def clear(self):
        """Drop any uncommitted messages without prompting (caller confirmed discard)."""
        messages.set(None)

    def discard(self):
        from tkinter import messagebox

        self._remember()
        if any(self.entries.values()) and not messagebox.askokcancel(
            "メッセージを破棄",
            "AIへのメッセージを送らずに閉じますか？\nキャンセルすると入力を残して戻ります．",
            parent=self._dialog_parent(),
            default="cancel",
        ):
            return False
        messages.set(None)
        return True
