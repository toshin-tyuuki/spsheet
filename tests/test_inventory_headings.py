"""見出しとして保存する行の契約．判断できないタブの値を渡さないことを確かめる．"""

import json
import unittest

from spsheet_auto import inventory_fetch
from spsheet_auto import inventory_headings as headings

BOLD = {"userEnteredFormat": {"textFormat": {"bold": True}}}


def cell(value, style=None):
    kind = "stringValue" if isinstance(value, str) else "boolValue" if isinstance(value, bool) else "numberValue"
    return ({"effectiveValue": {kind: value}} if value is not None else {}) | (style or {})


def rows(*lines, bold=()):
    return {
        (y, x): cell(value, BOLD if y in bold else None)
        for y, line in enumerate(lines, 1)
        for x, value in enumerate(line, 1)
    }


class HeadingTest(unittest.TestCase):
    def test_the_first_row_is_a_heading_only_when_it_stands_out(self):
        people = ("山田太郎", 46011, 3), ("佐藤", 46012, 4), ("鈴木さくら", 46013, 5)
        text = ("山田太郎", "数学", "渋谷"), ("佐藤花子", "英語", "新宿")
        memo = ("山田太郎", "済", "可"), ("佐藤花子", "連絡待ちのため保留", "都合が合えば可"), ("鈴木", "済", "不可")
        for expected, name, cells in (
            (True, "型が違う", rows(("氏名", "日付", "時限"), *people)),
            (True, "2行目が空欄", rows(("氏名", "日付", "時限"), (), *people)),
            (True, "1行目だけ太字", rows(("氏名", "教科", "校舎"), *text, bold=(1,))),
            (False, "データだけ", rows(*people)),
            (False, "日本語だけの見出し", rows(("氏名", "教科", "校舎"), *text)),
            (False, "長さの違う備考", rows(*memo)),
            (False, "データが1行", rows(("氏名", "日付", "時限"), people[0])),
            (False, "太字の1行だけ", rows(("山田太郎", "数学", "渋谷"), ("", None), bold=(1,))),
            (False, "値が1つ", rows(("山田太郎",), (1,), (2,), bold=(1,))),
            (False, "1行おきの太字", rows(*text, *text, bold=(1, 3))),
            (False, "太字のデータ", rows(*people, bold=(1,))),
            (False, "空", {}),
        ):
            with self.subTest(name):
                self.assertIs(headings.looks_like_heading(cells), expected)

    def test_a_value_that_is_data_is_not_kept(self):
        for value in (
            "taro@example.test",
            "担当 taro@example.test",
            "０９０-1234-5678",
            "連絡先 090-1234-5678",
            "12/20(日)",
            "2026年12月20日",
            "10:30",
            "あ" * 101,
            3,
            None,
            " ",
        ):
            with self.subTest(value):
                self.assertIsNone(headings.heading_text(cell(value)))
        for value in ("氏名", "4月", "1限", "第2希望", "ご希望の日時をお答えください．"):
            with self.subTest(value):
                self.assertEqual(headings.heading_text(cell(value)), value)

    def test_only_the_marked_row_is_read_and_undecided_tabs_return_nothing(self):
        area = {"startRowIndex": 2, "endRowIndex": 9, "startColumnIndex": 1, "endColumnIndex": 3}
        frozen = {"frozenRowCount": 2}
        table = {"tables": [{"range": area}], "basic_filter": {"range": {"startRowIndex": 5}}}
        color = {"rowProperties": {"headerColorStyle": {"themeColor": "ACCENT1"}}}
        cases = (
            (frozen | {}, table, "'t0'!B3:C3"),
            (frozen, {"basic_filter": {"range": area}}, "'t1'!B3:C3"),
            (frozen, {"banded_ranges": [{"range": area} | color]}, "'t2'!B3:C3"),
            (frozen, {"banded_ranges": [{"range": area, "rowProperties": {"firstBandColor": {}}}]}, "'t3'!A2:D2"),
            ({}, {}, "'t4'!1:6"),
        )
        sheets = [
            {
                "properties": {
                    "sheetId": number,
                    "title": f"t{number}",
                    "sheetType": "GRID",
                    "gridProperties": {"rowCount": 20, "columnCount": 4, **grid},
                },
                **found,
            }
            for number, (grid, found, _) in enumerate(cases)
        ]
        asked = []

        class Client:
            def fetch_sheet_metadata(self, ident, params):
                asked.extend(params["ranges"])
                data = [
                    {"startRow": 2, "startColumn": 1, "rowData": [{"values": [cell("氏名"), cell("a@example.test")]}]}
                ]
                people = [{"values": [cell("山田太郎"), cell(n)]} for n in range(3)]
                return {
                    "spreadsheetId": ident,
                    "sheets": [
                        {"properties": sheet["properties"], "data": data if number < 3 else [{"rowData": people}]}
                        for number, sheet in enumerate(sheets)
                    ],
                }

        found, unknown = inventory_fetch._headers(Client(), "book", sheets)
        self.assertEqual(asked, [area for _, _, area in cases])
        self.assertEqual(
            [(h["sheet"], h["cell"], h["value"]) for h in found[:3]], [(f"t{n}", "B3", "氏名") for n in range(3)]
        )
        self.assertEqual(
            [(h["sheet"], h["cell"]) for h in found[3:]], [("t3", "A2")]
        )  # 固定行は人が付けた目印として扱う．
        self.assertEqual(unknown, [4])
        self.assertNotIn("t4", json.dumps(found))


if __name__ == "__main__":
    unittest.main()
