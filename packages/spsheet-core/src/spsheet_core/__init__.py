import re

ID = re.compile(r"^[a-zA-Z0-9_-]{20,}$")
URL_ID = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})(?:[/?#]|$)", re.IGNORECASE)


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
