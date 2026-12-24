"""Open five user-operable sample screens using synthetic data only."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCREENS = ("cells", "structure", "gas", "write", "manage")


def launch():
    if sys.platform != "win32":
        raise SystemExit("サンプルをまとめて開くにはWindowsで実行してください．")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if not pythonw.is_file():
        raise SystemExit("pythonw.exe が見つかりません．uv環境を確認してください．")
    for screen in SCREENS:
        subprocess.Popen([str(pythonw), str(Path(__file__).resolve()), screen], cwd=ROOT)


def run(screen):
    import tkinter as tk
    from contextlib import ExitStack
    from tkinter import filedialog, messagebox
    from unittest.mock import Mock, patch

    if str(ROOT / "tests") not in sys.path:
        sys.path.insert(0, str(ROOT / "tests"))
    from offline import OfflineProject
    from spsheet_core import access, google
    from spsheet_core.review_style import new_root

    with ExitStack() as stack:
        project = OfflineProject()
        stack.callback(project.doCleanups)
        project.setUp()
        assert access.home().is_relative_to(project.folder) and project.project.resolve().is_relative_to(project.folder)

        def unavailable(*args, **kwargs):
            messagebox.showinfo("サンプル", "サンプルではファイルの選択やブラウザーの起動はできません．")
            return ""

        for name in ("asksaveasfilename", "askopenfilename", "askopenfilenames", "askdirectory"):
            stack.enter_context(patch.object(filedialog, name, unavailable))
        stack.enter_context(patch("webbrowser.open", unavailable))
        title = tk.Wm.title

        def sample_title(window, value=None):
            return title(window, f"【サンプル】{value}" if value else value)

        stack.enter_context(patch.object(tk.Wm, "title", sample_title))
        stack.enter_context(patch.object(google, "reader", side_effect=RuntimeError("sample is offline")))
        stack.enter_context(patch.object(google, "writer", side_effect=RuntimeError("sample is offline")))

        if screen == "cells":
            from spsheet_get.cell_args import Suggestion
            from spsheet_get.cell_selection import parse_range
            from spsheet_get.review_cells import CellReview
            from test_review_cells import SID, SheetInfo, fake_client

            sheets = [SheetInfo("名簿", 100, 26), SheetInfo("評価", 30, 5)]
            suggestion = Suggestion(
                SID,
                (parse_range("'名簿'!A2:B10"),),
                purpose="氏名を仮名にして点数を確認する",
                groups=((parse_range("'名簿'!A2:A10"), "氏名"),),
                project=project.project,
            )
            root = new_root()
            app = CellReview(root, client_factory=lambda: fake_client(sheets, []), suggestion=suggestion, share=True)
            root.mainloop()
        elif screen == "structure":
            from spsheet_get.execution import _choose_structure_disclosure

            _choose_structure_disclosure(
                "demo",
                "1SyntheticSpreadsheetId0123456789AB",
                title="合成台帳",
                allow_manage=True,
                auto_fetch_title=False,
            )
        elif screen == "gas":
            from spsheet_get import cell_exports, gas
            from test_gas import BOUND

            folder = gas.ensure_folder(project.project, BOUND, "サンプル売上")
            (folder / "gas" / "Code.gs").write_text(
                "function onEdit(e) {\n  const sheet = e.source.getActiveSheet();\n"
                "  sheet.getRange('A1').setValue('確認用');\n}\n",
                encoding="utf-8",
            )
            root = new_root()
            app = gas.GasReview(root, project.project, BOUND, cell_exports.project_pseudonyms(project.project))
            app.reload()
            root.mainloop()
        elif screen == "write":
            from spsheet_write import cli
            from spsheet_write.engine import Store
            from test_write import PLAN, metadata

            store = project.history(Store)
            client = Mock()
            client.fetch_sheet_metadata.return_value = metadata()
            stack.enter_context(patch.object(access, "run", side_effect=lambda callback, **kw: callback(store)))
            stack.enter_context(patch.object(google, "writer", return_value=client))
            cli.execute_local(PLAN, require_review=True, project=None, report=lambda *_: None)
        elif screen == "manage":
            from spsheet_auto import cli
            from spsheet_write.engine import Store

            store = project.history(Store)
            first = "synthetic-ledger-0123456789"
            store.register_book(first, "合成 経理台帳")
            store.update(first, {"structure": ("許可", 0), "delete": ("禁止", 0)}, auto_disclosure="limited")
            store.log(first, "取得", "構造")
            store.create_attempt(
                first,
                "sheets_write",
                request_ref="R-" + "a" * 32,
                proposal_ref="b" * 64,
                state="UNKNOWN",
                selected_count=3,
                unselected_count=1,
            )
            store.register_book("synthetic-ledger-9876543210", "合成 入金台帳")
            cli.dashboard(store, auto_fetch=False)
        else:
            raise SystemExit(f"不明な画面: {screen}")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        launch()
    elif len(sys.argv) == 2:
        try:
            run(sys.argv[1])
        except Exception as exc:
            if sys.stderr is None:
                from tkinter import messagebox

                messagebox.showerror("サンプル", f"{sys.argv[1]} の起動・操作に失敗しました．\n{exc}")
            raise
    else:
        raise SystemExit("usage: python scripts/sample_ui.py [cells|structure|gas|write|manage]")
