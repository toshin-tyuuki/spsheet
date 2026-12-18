"""Own the Tk interpreter and pending callbacks for one receiver request."""
from contextlib import suppress


class TaskReviewShell:
    def __init__(self):
        import tkinter as tk

        from spsheet_core import review_style

        self.root = tk.Tk()
        self._tk = tk
        self._style = review_style
        self._value = None
        self._cancel = lambda: self.finish(1)

    def screen(self, title, width, height, *, min_width, min_height, heading):
        """Clear the window and lay out the common confirmation frame (see review_frame)."""
        from tkinter import ttk
        from spsheet_core import review_frame

        for child in self.root.winfo_children():
            child.destroy()
        self.root.protocol("WM_DELETE_WINDOW", lambda: self._cancel())
        self.root.bind("<Escape>", lambda _event: self._cancel())
        self._style.configure(self.root)
        self.root.title(title)
        self._style.fit_window(self.root, width, height, min_width=min_width, min_height=min_height)
        frame = ttk.Frame(self.root, padding=(20, 14))
        frame.pack(fill="both", expand=True)
        self._cancel = lambda: self.finish(1)
        return review_frame.build(frame, heading)

    def finish(self, value):
        self._value = value
        self.root.quit()

    def wait(self):
        self.root.mainloop()
        return self._value

    def destroy(self):
        self._cancel = None
        # Commands registered by after() must not outlive this request's root.
        with suppress(self._tk.TclError):
            for callback_id in self.root.after_info():
                with suppress(self._tk.TclError):
                    self.root.after_cancel(callback_id)
        with suppress(self._tk.TclError):
            self.root.destroy()
