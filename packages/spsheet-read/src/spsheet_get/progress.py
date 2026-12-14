"""Progress for a long extraction, written to standard error.

At a terminal: one line that is redrawn in place (bar, percent, sheets done,
elapsed time, estimated time left, current sheet), refreshed every second so a
single huge sheet still shows that the run is alive. Anywhere else (an AI
tool, a pipe, a log): two short lines only, one at the start and one at the
end, so the output stays small. Progress never stops an extraction: if the
stream cannot be written, it turns itself off.
"""

from __future__ import annotations

import sys
import threading
import time
import unicodedata

BAR_WIDTH = 24
NAME_WIDTH = 24
TICK_SECONDS = 1.0


def format_seconds(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds}秒" if seconds < 60 else f"{seconds // 60}分{seconds % 60:02d}秒"


def display_width(text: str) -> int:
    """Terminal columns: full-width characters take two."""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


class Progress:
    def __init__(self, stream=None) -> None:
        self.stream = sys.stderr if stream is None else stream
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.enabled = True
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.rows: list[int] = []
        self.index = 0
        self.name = ""
        self.sheets_total = 0
        self.phase_started = self.started
        self.done_rows = 0
        self.sheet_started = self.started
        self.rate: float | None = None
        self.shown = 0
        self.ticker: threading.Thread | None = None

    def _write(self, text: str) -> None:
        if not self.enabled:
            return
        try:
            self.stream.write(text)
            self.stream.flush()
        except (UnicodeError, OSError, ValueError):
            self.enabled = False

    def begin(self, rows: list[int]) -> None:
        """A spreadsheet with these row counts (one per sheet) is about to be read."""
        with self.lock:  # the ticker may be drawing the previous spreadsheet
            self.rows = [max(1, int(r)) for r in rows]
            self.sheets_total += len(self.rows)
            self.index, self.done_rows, self.name, self.rate = 0, 0, "", None
            self.phase_started = time.monotonic()
        if not self.tty:
            self._write(f"取得開始: シート {len(self.rows)} 枚\n")
        elif self.ticker is None:
            self.ticker = threading.Thread(target=self._tick, daemon=True)
            self.ticker.start()

    def sheet(self, index: int, name: str) -> None:
        """Sheet number `index` (from 0) of the current spreadsheet is about to be read."""
        with self.lock:
            self.index, self.name = index, name
            self.done_rows = sum(self.rows[:index])
            self.sheet_started = time.monotonic()
            # seconds per row so far; the estimate is fixed per sheet, so it counts down instead of growing on a slow sheet
            self.rate = (self.sheet_started - self.phase_started) / self.done_rows if self.done_rows else None
            self._draw()

    def _tick(self) -> None:
        while not self.stop.wait(TICK_SECONDS):
            with self.lock:
                if self.stop.is_set():
                    return
                self._draw()

    def _draw(self) -> None:
        if not (self.tty and self.rows):
            return
        total = sum(self.rows)
        share = self.done_rows / total
        now = time.monotonic()
        remaining = self.rate * (total - self.done_rows) - (now - self.sheet_started) if self.rate else 0
        left = f"  残り約{format_seconds(remaining)}" if remaining >= 1 else ""
        filled = int(BAR_WIDTH * share)
        name = "".join(c if c.isprintable() else " " for c in self.name)[:NAME_WIDTH]
        line = (f"[{'#' * filled}{'-' * (BAR_WIDTH - filled)}] {share:4.0%}  {self.index + 1}/{len(self.rows)}枚"
                f"  経過{format_seconds(time.monotonic() - self.started)}{left}  {name}")
        width = display_width(line)
        self._write("\r" + line + " " * max(0, self.shown - width))
        self.shown = width

    def close(self, ok: bool) -> None:
        """Clear the line; after a success, print one summary line."""
        self.stop.set()
        if self.ticker is not None:
            self.ticker.join(timeout=1.0)
        with self.lock:
            if self.tty and self.shown:
                self._write("\r" + " " * self.shown + "\r")
                self.shown = 0
            if ok:
                self._write(f"完了: シート {self.sheets_total} 枚，{format_seconds(time.monotonic() - self.started)}\n")
