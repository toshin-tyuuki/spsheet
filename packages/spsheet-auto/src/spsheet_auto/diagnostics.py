"""Human-run checks for the local spsheet environment."""
import importlib.util
from pathlib import Path
import sys

from spsheet_core import protection

ROOT = protection.ROOT


def checks(*, root=ROOT, python_version=None, find_spec=None, tk=None):
    """Return simple setup checks without reading user settings or credentials."""
    python_version = python_version or sys.version_info
    find_spec = find_spec or importlib.util.find_spec
    rows = [
        ("作業フォルダ", Path.cwd().resolve() == root.resolve(), "リポジトリのルートでコマンドを実行してください．"),
        ("Python 3.14 以降", python_version >= (3, 14), "uv sync --locked を実行してから uv run を使ってください．"),
        ("spsheet共通パッケージ", find_spec("spsheet_core") is not None,
         "uv sync --locked を実行してください．"),
        ("Google Sheets接続ライブラリ", find_spec("gspread") is not None,
         "uv sync --locked を実行してください．"),
    ]
    try:
        if tk is None:
            import tkinter as tk
        window = tk.Tk()
        try:
            window.withdraw()
            window.update_idletasks()
        finally:
            try:
                window.destroy()
            except Exception:
                pass
        gui_ok = True
    except Exception:
        gui_ok = False
    rows.append(("確認画面", gui_ok, "Tkが利用でき，ウィンドウを表示できる環境で再実行してください．"))

    issue = protection.warning()
    rows.append(("実行前フックの保護対象", issue is None,
                 "フックの保護対象に未コミットの変更がないか，開発用の環境で実行していないかを確認してください．"))
    return rows


def main():
    rows = checks()
    for label, ok, guidance in rows:
        print(f"{'OK' if ok else '要対応'}　{label}")
        if not ok:
            print(f"  {guidance}")
    print("鍵，ユーザー設定，許可履歴，実シートへの接続は検査していません．")
    return 0 if all(ok for _, ok, _ in rows) else 1
