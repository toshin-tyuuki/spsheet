from pathlib import Path
import re

ID = re.compile(r"^[a-zA-Z0-9_-]{20,}$")


def default_inbox() -> Path:
    return Path.home() / ".spsheet-inbox"


def column(index: int) -> str:
    result = ""
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


def cell(row: int, col: int) -> str:
    return f"{column(col)}{row}"


def column_number(label: str) -> int:
    value = 0
    for char in label:
        value = value * 26 + ord(char) - ord("A") + 1
    return value
