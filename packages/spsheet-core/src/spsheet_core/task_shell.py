"""Own the Tk interpreter and pending callbacks for one receiver request."""

class TaskReviewShell:
    def __init__(self):
        import tkinter as tk

        from spsheet_core import review_style

        self.root = tk.Tk()
        self._tk = tk
        self._style = review_style
        self._value = None
        self._cancel = lambda: self.finish(1)

    def screen(self, title, width, height, *, min_width, min_height):
        from tkinter import ttk

        for child in self.root.winfo_children():
            child.destroy()
        self.root.protocol("WM_DELETE_WINDOW", lambda: self._cancel())
        self.root.bind("<Escape>", lambda _event: self._cancel())
        self._style.configure(self.root)
        self.root.title(title)
        self._style.fit_window(self.root, width, height, min_width=min_width, min_height=min_height)
        frame = ttk.Frame(self.root, padding=(20, 14))
        frame.pack(fill="both", expand=True)
        footer = ttk.Frame(frame)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        self._style.divider(frame, side="bottom", pady=(8, 0))
        self._cancel = lambda: self.finish(1)
        return frame, footer

    def finish(self, value):
        self._value = value
        self.root.quit()

    def wait(self):
        self.root.mainloop()
        return self._value

    def destroy(self):
        self._cancel = None
        try:
            if self.root.winfo_exists():
                # Remove debounce/poll callbacks before destroying their Tcl
                # command bindings. A finished receiver request can otherwise
                # leave an `after` callback queued on the short-lived root.
                try:
                    pending = self.root.tk.call("after", "info")
                    if isinstance(pending, str):
                        pending = (pending,) if pending else ()
                    for callback_id in pending:
                        self.root.after_cancel(callback_id)
                except self._tk.TclError:
                    pass
                self.root.destroy()
        except self._tk.TclError:
            pass
