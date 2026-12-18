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
        if (type(target) is not int or not 0 <= target <= 500 or target in seen
                or type(text) is not str or not text.strip() or len(text) > 500
                or any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in text)):
            raise ValueError
        seen.add(target)
        total += len(text)
    if total > 4000:
        raise ValueError


class Feedback:
    def __init__(self, parent, labels=(), *, toggle_parent=None):
        from tkinter import ttk
        self.frame = ttk.Frame(parent)
        self.frame.pack(fill="x")
        self.entries = {}
        self.labels = {0: "依頼全体"}
        self.labels.update(labels if isinstance(labels, dict) else enumerate(labels, 1))
        host = toggle_parent if toggle_parent is not None else self.frame
        self.toggle = ttk.Button(host, text="＋ AIへのメッセージ", command=self._toggle)
        if toggle_parent is not None:
            self.toggle.pack(side="left", padx=(6, 0))
        else:
            self.toggle.pack(anchor="w")
        self.row = ttk.Frame(self.frame)
        self.selector = ttk.Combobox(self.row, state="readonly", width=18,
                                     values=list(self.labels.values()))
        self.selector.current(0)
        if len(self.labels) > 1:
            self.selector.pack(side="left", padx=(0, 6))
        self.entry = ttk.Entry(self.row)
        self.entry.pack(fill="x", expand=True)
        self.index = 0
        self.selector.bind("<<ComboboxSelected>>", self._select)

    def _remember(self):
        self.entries[self.index] = self.entry.get().strip()

    def _select(self, _event):
        self._remember()
        self.index = list(self.labels)[self.selector.current()]
        self.entry.delete(0, "end")
        self.entry.insert(0, self.entries.get(self.index, ""))

    def _toggle(self):
        self._remember()
        count = sum(bool(v) for v in self.entries.values())
        if self.row.winfo_manager():
            self.row.pack_forget()
            self.toggle.configure(text="＋ AIへのメッセージ" + (f"（{count}件）" if count else ""))
        else:
            self.toggle.configure(text="− AIへのメッセージ")
            self.row.pack(fill="x", pady=4)
            self.entry.focus_set()

    def commit(self):
        from tkinter import messagebox
        self._remember()
        items = [{"target": k, "text": v} for k, v in self.entries.items() if v]
        if items:
            try:
                validate(items)
            except ValueError:
                messagebox.showerror("AIへのメッセージ", "メッセージは1件につき1行で500文字以内，合計4,000文字以内で入力してください．",
                                     parent=self.frame)
                return False
        messages.set(items or None)
        return True

    def discard(self):
        from tkinter import messagebox
        self._remember()
        if any(self.entries.values()) and not messagebox.askokcancel(
                "メッセージを破棄", "入力したメッセージを送らずに閉じますか？", parent=self.frame, default="cancel"):
            return False
        messages.set(None)
        return True
