"""Measure actual Tk review layout without connecting to a spreadsheet."""
import os
import time
import unittest
from unittest.mock import Mock, patch

from spsheet_write import cli
from test_changes import metadata, plan, op


@unittest.skipIf(os.environ.get("SPSHEET_SKIP_GUI_TESTS"), "GUI disabled")
class NativeReview(unittest.TestCase):
    def test_ten_thousand_cells(self):
        import tkinter as tk
        from tkinter import ttk
        try:
            tk.Tk().destroy()
        except tk.TclError:
            self.skipTest("no display")
        http = Mock()
        meta = metadata()
        meta["sheets"][0]["properties"]["gridProperties"]["rowCount"] = 10000
        old = [{"values": [{"userEnteredValue": {"numberValue": i}}]} for i in range(10000)]
        http.fetch_sheet_metadata.side_effect = [meta, {"spreadsheetId": meta["spreadsheetId"], "sheets": [{"properties": {"sheetId": 0, "title": "明細", "sheetType": "GRID"},
                                                                    "data": [{"rowData": old}]}]}]
        proposal = plan(op("write", range="A1:A10000", values=[[f"新しい値 {n}"] for n in range(1, 10001)]))
        start = time.perf_counter()
        observed = cli.target(http, proposal)
        ready = time.perf_counter()
        self.assertEqual(observed.batch.overwrites, 10000)
        self.assertEqual(len(observed.batch.requests), 1)

        def children(widget):
            for item in widget.winfo_children():
                yield item
                yield from children(item)

        def exercise(root):
            try:
                root.title("spsheet-test-10000")
                root.geometry("1024x700")
                root.update()
                widgets = list(children(root))
                details = next(w for w in widgets if isinstance(w, tk.Text))
                entry = next(w for w in widgets if isinstance(w, ttk.Entry))
                self.assertEqual(len(details.get("1.0", "end-1c").splitlines()), 100)
                self.assertIn("A1　0 →", details.get("1.0", "end"))
                if __name__ == "__main__":
                    print("Tk", root.tk.call("package", "require", "Tk"), "scaling", root.tk.call("tk", "scaling"),
                          "compile ms", round((ready-start)*1000, 1),
                          "first paint ms", round((time.perf_counter()-ready)*1000, 1))
                    if os.name == "nt":
                        from tk_screenshot import capture_tk_window
                        capture_tk_window(root, "sheets-10000.png")
                buttons = {w.cget("text"): w for w in widgets if isinstance(w, ttk.Button)}
                buttons["次へ"].invoke()
                self.assertTrue(buttons["前へ"].instate(["!disabled"]))
                buttons["前へ"].invoke()
                self.assertTrue(buttons["選択に戻る"].instate(["!disabled"]))
                entry.insert(0, "A10000")
                root.after(300, root.quit)
                root.tk.mainloop()
                self.assertIn("A10000　9999", details.get("1.0", "end"))
                self.assertNotIn("A1　0 →", details.get("1.0", "end"))
                self.assertEqual(observed.ticket.ordered_op_ids, (0,))
                self.assertEqual(len(observed.batch.requests[0]["updateCells"]["rows"]), 10000)
            finally:
                root.destroy()

        with patch.object(tk.Tk, "mainloop", exercise), patch.object(cli, "target", return_value=observed):
            self.assertEqual(cli.review_details(proposal, http, can_return=True), 1)
        http.batch_update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
