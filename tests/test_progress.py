import io
import unittest

from spsheet_get.progress import Progress, display_width, format_seconds


class FakeStream(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__()
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


class BrokenStream:
    def isatty(self):
        return False

    def write(self, _text):
        raise UnicodeEncodeError("cp932", "x", 0, 1, "cannot encode")

    def flush(self):
        pass


class NonTerminalTest(unittest.TestCase):
    def test_only_a_start_line_and_a_summary_line_are_written(self):
        stream = FakeStream(tty=False)
        progress = Progress(stream)
        progress.begin([10, 20, 30])
        for index in range(3):
            progress.sheet(index, f"シート{index}")
        progress.close(True)
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "取得開始: シート 3 枚")
        self.assertTrue(lines[1].startswith("完了: シート 3 枚，"))
        self.assertNotIn("\r", stream.getvalue())

    def test_a_failed_run_prints_no_summary(self):
        stream = FakeStream(tty=False)
        progress = Progress(stream)
        progress.begin([1])
        progress.close(False)
        self.assertEqual(stream.getvalue(), "取得開始: シート 1 枚\n")


class TerminalTest(unittest.TestCase):
    def test_bar_is_redrawn_in_place_weighted_by_rows_and_then_cleared(self):
        stream = FakeStream(tty=True)
        progress = Progress(stream)
        progress.begin([100, 100, 200])
        progress.phase_started -= 20  # as if 20 s had passed before the third sheet started
        progress.sheet(2, "名簿")
        drawn = stream.getvalue()
        self.assertTrue(drawn.startswith("\r["))
        self.assertIn("50%", drawn)
        self.assertIn("3/3枚", drawn)
        self.assertIn("残り約", drawn)
        self.assertNotIn("名簿", drawn)
        self.assertNotIn("\n", drawn)
        progress.close(True)
        self.assertTrue(stream.getvalue().endswith("\n"))
        self.assertIn("完了: シート 3 枚", stream.getvalue())
        self.assertTrue(progress.stop.is_set())

    def test_no_estimate_before_the_first_sheet_is_done(self):
        stream = FakeStream(tty=True)
        progress = Progress(stream)
        progress.begin([50, 50])
        progress.sheet(0, "a")
        self.assertNotIn("残り", stream.getvalue())
        progress.close(False)

    def test_unprintable_characters_in_a_sheet_name_are_replaced(self):
        stream = FakeStream(tty=True)
        progress = Progress(stream)
        progress.begin([1])
        progress.sheet(0, "a\nb\x1b[31m")
        self.assertNotIn("\x1b", stream.getvalue())
        self.assertNotIn("\nb", stream.getvalue())
        progress.close(False)


class WidthTest(unittest.TestCase):
    def test_full_width_characters_count_two_columns_when_the_line_is_cleared(self):
        stream = FakeStream(tty=True)
        progress = Progress(stream)
        progress.begin([1, 1])
        progress.sheet(0, "あいうえおかきくけこ")
        wide = progress.shown
        progress.sheet(1, "a")
        redrawn = stream.getvalue().rsplit("\r", 1)[1]
        self.assertNotIn("あいう", stream.getvalue())
        self.assertGreaterEqual(wide, display_width(redrawn.rstrip()))
        self.assertEqual(wide, display_width(redrawn))  # padded to the earlier width, in terminal columns
        self.assertEqual(display_width("経過あ1"), 7)
        progress.close(False)


class SafetyTest(unittest.TestCase):
    def test_an_unwritable_stream_turns_progress_off_without_raising(self):
        progress = Progress(BrokenStream())
        progress.begin([1])
        progress.close(True)
        self.assertFalse(progress.enabled)

    def test_seconds_are_formatted_for_people(self):
        self.assertEqual((format_seconds(5), format_seconds(59.9), format_seconds(125)), ("5秒", "59秒", "2分05秒"))


if __name__ == "__main__":
    unittest.main()
