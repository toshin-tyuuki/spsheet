import re

ID = re.compile(r"^[a-zA-Z0-9_-]{20,}$")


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
    value = 0
    for char in label:
        value = value * 26 + ord(char) - ord("A") + 1
    return value
