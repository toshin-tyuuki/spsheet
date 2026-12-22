"""棚卸しで，各タブの見出しの行を手がかりから決める．

手がかりのないタブからは何も返さない．1行目がデータのタブで，氏名などを
見出しとして保存しないためである．判断できないときも返さない．比較のために読んだ値は保存しない．
"""

import re
import unicodedata
from itertools import combinations

FIELDS = (
    "spreadsheetId,sheets(properties(sheetId,title,sheetType),data(startRow,startColumn,rowData(values("
    "effectiveValue(stringValue,numberValue,boolValue),"
    "userEnteredFormat(backgroundColorStyle,textFormat(bold))))))"
)
COMPARED_ROWS = 6
_MAX_LENGTH = 100
_WHITE = {"rgbColor": {"red": 1, "green": 1, "blue": 1}}
# 数字と区切りだけの値（番号，電話，日付，時刻），年月日，文中のメールアドレスと電話番号．
_DATA = re.compile(
    r"[\d\s()+\-./:,]*\d[\d\s()+\-./:,]*(?:\([月火水木金土日]\))?"
    r"|(?:\d{2,4}年)?\d{1,2}月\d{1,2}日.*"
    r"|.*[^\s@]@[^\s@]+\.[^\s@].*"
    r"|.*(?<!\d)0\d{1,4}-\d{1,4}-\d{3,4}(?!\d).*",
    re.S,
)


def marked_rows(sheet):
    """テーブル，フィルタ，交互の背景色，固定行の順に調べ，見出しの (行, 左端の列, 右端の列) を1始まりで返す．"""
    grid = sheet["properties"]["gridProperties"]
    banded = [
        item
        for item in sheet.get("banded_ranges", ())
        if {"headerColor", "headerColorStyle"} & (item.get("rowProperties") or {}).keys()
    ]
    for found in (sheet.get("tables"), [sheet.get("basic_filter") or {}], banded):
        areas = [item["range"] for item in found or () if item.get("range")]
        if areas:
            return [
                (
                    area.get("startRowIndex", 0) + 1,
                    area.get("startColumnIndex", 0) + 1,
                    area.get("endColumnIndex", grid["columnCount"]),
                )
                for area in areas
            ]
    frozen = grid.get("frozenRowCount", 0)
    return [(frozen, 1, grid["columnCount"])] if frozen else []


def looks_like_heading(cells):
    """先頭の数行のセル {(行, 列): セル} を比べ，1行目だけが違うかを返す．"""
    first = {col: value for (row, col), cell in cells.items() if row == 1 and (value := _value(cell)) not in (None, "")}
    # 値が1つだけの行は，題名や氏名と区別できない．
    if len(first) < 2 or any(not isinstance(value, str) or is_data(value) for value in first.values()):
        return False
    # 比べる値がなければ，色や太字の付いた1行だけのデータと区別できない．
    if all(row == 1 or _value(cell) in (None, "") for (row, _), cell in cells.items()):
        return False
    below = range(2, COMPARED_ROWS + 1)
    styled = 0
    for col in first:
        style = _style(cells[1, col])
        styled += style != _style({}) and all(style != _style(cells.get((row, col), {})) for row in below)
    if styled * 2 > len(first):
        return True
    compared = differing = 0
    for col, value in first.items():
        body = [found for row in below if (found := _value(cells.get((row, col), {}))) not in (None, "")]
        if len(body) < 2:  # 1件だけでは，その列の値の傾向が分からない．
            continue
        compared += 1
        alike = not any(_differs(a, b) for a, b in combinations(body, 2))
        differing += alike and all(_differs(value, found) for found in body)
    return compared >= 2 and differing * 2 > compared


def heading_text(cell):
    """見出しとして保存する文字列を返す．文字列でない値と，データらしい値はNoneにする．"""
    value = _value(cell)
    return value if isinstance(value, str) and value.strip() and not is_data(value) else None


def is_data(value):
    return len(value) > _MAX_LENGTH or bool(_DATA.fullmatch(unicodedata.normalize("NFKC", value).strip()))


def _value(cell):
    return next(iter((cell.get("effectiveValue") or {}).values()), None)


def _style(cell):
    style = cell.get("userEnteredFormat") or {}
    color = style.get("backgroundColorStyle")
    return bool((style.get("textFormat") or {}).get("bold")), None if color == _WHITE else color


def _differs(value, below):
    """値の型，主な文字種，文字数のどれかが大きく違うかを返す．"""
    if not isinstance(value, str) or not isinstance(below, str):
        return type(value) is not type(below)
    short, long = sorted((len(value), len(below)))
    return _script(value) != _script(below) or (long >= short * 3 and long - short >= 4)


def _script(value):
    """もっとも多い文字の種類．かなと漢字は，氏名どうしでも混ざり方が違うため区別しない．"""
    kinds = [
        "digit" if c.isdigit() else "latin" if c.isascii() else "other"
        for c in unicodedata.normalize("NFKC", value)
        if c.isalnum()
    ]
    return max(("other", "latin", "digit"), key=kinds.count) if kinds else None
