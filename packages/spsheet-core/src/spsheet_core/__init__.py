import json
import os
import re
import sys

ID = re.compile(r"^[a-zA-Z0-9_-]{20,}$")
URL_ID = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})(?:[/?#]|$)", re.IGNORECASE)
MAX_COLUMN = 18_278
CELL_RE = re.compile(r"(?P<col_abs>\$?)(?P<col>[A-Za-z]{1,3})(?P<row_abs>\$?)(?P<row>[1-9][0-9]*)")


def extract_id(text: str | None) -> str | None:
    if not isinstance(text, str):
        return None
    match = URL_ID.search(text)
    if match:
        return match.group(1)
    return text if ID.fullmatch(text) else None


def column(index: int) -> str:
    if index < 1:
        raise ValueError("column index must be >= 1")
    result = ""
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


def cell(row: int, col: int) -> str:
    return f"{column(col)}{row}"


def column_number(label: str) -> int:
    if not isinstance(label, str) or not label or not label.isascii() or not label.isalpha():
        raise ValueError("column label must contain ASCII letters A-Z")
    value = 0
    for char in label.upper():
        value = value * 26 + ord(char) - ord("A") + 1
    return value


def parse_cell(text, *, any_case=True, absolute=True, row_digits=9):
    """(row, column) for one A1 cell, or None. Strict spellings pass any_case=False
    (lowercase columns rejected) or absolute=False ($ rejected); row_digits caps
    the row's digits before int() so overlong rows stay a parse failure."""
    if not isinstance(text, str):
        return None
    match = CELL_RE.fullmatch(text)
    if (
        match is None
        or (not any_case and match["col"] != match["col"].upper())
        or (not absolute and (match["col_abs"] or match["row_abs"]))
        or len(match["row"]) > row_digits
    ):
        return None
    return int(match["row"]), column_number(match["col"])


def quote_sheet(title: str) -> str:
    """One sheet title as a quoted A1 sheet name, without the trailing !."""
    return "'" + title.replace("'", "''") + "'"


def unquote_sheet(text: str) -> str | None:
    """The title inside a quoted sheet name, or None when text is not quoted."""
    if len(text) >= 2 and text.startswith("'") and text.endswith("'"):
        return text[1:-1].replace("''", "'")
    return None


def json_bytes(value, **kwargs) -> bytes:
    """UTF-8 JSON bytes with non-ASCII kept as is; callers pass their own options."""
    kwargs.setdefault("ensure_ascii", False)
    return json.dumps(value, **kwargs).encode("utf-8")


# Set by an AI agent for the commands it runs. Add a name only after seeing it in that agent's own shell.
AGENT_VARIABLES = ("CLAUDECODE", "AI_AGENT", "CODEX_THREAD_ID", "MUSE_THREAD_ID", "ANTIGRAVITY_AGENT")


def require_person() -> None:
    """Stop a command only a person may run when an AI agent started this process.

    This catches mistakes the hook cannot see, such as a script that calls the CLI.
    """
    if any(os.environ.get(name) for name in AGENT_VARIABLES):
        raise SystemExit("この操作は人だけが実行できます．AIの画面からではなく，別の端末を開いて人が実行してください．")


def utf8_stdio(*, stderr=True) -> None:
    """Reconfigure the standard streams to UTF-8 where the stream supports it."""
    for stream in (sys.stdout, sys.stderr) if stderr else (sys.stdout,):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
