"""Offline planning and preview, plus an interactive, human-only writer."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import secrets
import sys

from .plan import FUNCTIONS, Plan
from .changes import (ChangePlan, ReviewError, approval_groups, compile_changes, describe,
                      destructive, load_plan, selected_plan, snapshot)

FIELDS = "properties(title),sheets(properties(sheetId,title,sheetType,gridProperties(rowCount,columnCount)))"


def target(http, plan):
    if isinstance(plan, ChangePlan):
        return snapshot(http, plan, FIELDS)
    meta = http.fetch_sheet_metadata(plan.spreadsheet_id, params={"fields": FIELDS})
    tabs = [sheet["properties"] for sheet in meta["sheets"]]
    if any(tab["title"].casefold() == plan.title.casefold() for tab in tabs):
        raise ReviewError("同名のタブがあります．既存タブは変更しません．")
    source = next((tab for tab in tabs if tab.get("sheetId", 0) == plan.source_id), None)
    if not source or source["title"] != plan.source or source.get("sheetType") != "GRID":
        raise ReviewError("元タブのID・名前・種類が一致しません．構造を再取得してください．")
    grid = source["gridProperties"]
    _, top, right, bottom = plan.bounds
    if (bottom or top + 1) > grid["rowCount"] or right > grid["columnCount"]:
        raise ReviewError("元タブの大きさを超えています．参照範囲を確認してください．")
    return meta["properties"]["title"], source


def apply_once(http, plan, reviewed):
    if isinstance(plan, ChangePlan):
        if not reviewed[3].requests:
            return None
        if target(http, plan)[:3] != reviewed[:3]:
            raise ReviewError("確認後にファイルの構造か対象セルが変わったため，適用を中止しました．提案を開き直してください．")
        batch = reviewed[3]
        http.batch_update(plan.spreadsheet_id, {"requests": batch.requests})
        return batch.gid
    if target(http, plan) != reviewed:
        raise ReviewError("確認中にファイル名または元タブの構造が変わりました．")
    # Sheets rejects a colliding ID in addSheet, invalidating the entire batch.
    new_id = secrets.randbelow(2**31 - 1) + 1
    http.batch_update(plan.spreadsheet_id, plan.batch(new_id))
    return new_id


def choose_changes(plan, groups, defaults):
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    root = tk.Tk()
    root.title("変更を選択  |  spsheet")
    ui.configure(root)
    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="適用する変更を選択", style="Title.TLabel").pack(anchor="w")
    ttk.Label(frame, text=plan.purpose, wraplength=600).pack(anchor="w", pady=6)
    ttk.Label(frame, text="関連する操作はまとめて選べます．削除・消去を含む項目は必要な場合だけ選んでください．",
              style="Hint.TLabel", wraplength=600).pack(anchor="w")
    body = ttk.Frame(frame)
    body.pack(fill="both", expand=True, pady=14)
    view = tk.Text(body, width=84, height=18, wrap="char", font="TkTextFont",
                   background=ui.PAPER, foreground=ui.INK, relief="flat", spacing3=4)
    scroll = ttk.Scrollbar(body, command=view.yview)
    view.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    view.pack(fill="both", expand=True)
    choices = []
    result = None

    def refresh():
        count = sum(len(g) for g, checked in zip(groups, choices) if checked.get())
        next_button.configure(state="normal" if count else "disabled", text=f"選択内容を確認（{count} 件）")

    def proceed():
        nonlocal result
        result = [var.get() for var in choices]
        root.destroy()

    lines = compile_changes(plan).lines
    for indices, default in zip(groups, defaults, strict=True):
        var = tk.BooleanVar(root, value=default)
        choices.append(var)
        names = list(dict.fromkeys(plan.changes[i]["sheet"] for i in indices))
        danger = any(destructive(plan.changes[i]) for i in indices)
        labels = list(dict.fromkeys(plan.changes[i]["group"] for i in indices if "group" in plan.changes[i]))
        title = "・".join(labels + names)
        if len(title) > 36:
            title = title[:35] + "…"
        caption = ("削除・消去あり　" if danger else "") + title
        view.window_create("end", window=ttk.Checkbutton(view, text=caption, variable=var, command=refresh))
        view.insert("end", "\n" + "\n".join("    " + lines[i] for i in indices) + "\n\n")
    view.configure(state="disabled")
    ttk.Button(frame, text="閉じる", command=root.destroy).pack(side="left")
    next_button = ttk.Button(frame, style="Primary.TButton", command=proceed)
    next_button.pack(side="right")
    refresh()
    root.mainloop()
    return result


def review(plan, http=None):
    if not isinstance(plan, ChangePlan) or http is None:
        return review_details(plan, http)
    groups = approval_groups(plan)
    choices = [not any(destructive(plan.changes[i]) for i in group) for group in groups]
    if choices == [True]:
        return review_details(plan, http)
    while True:
        choices = choose_changes(plan, groups, choices)
        if not choices:
            return 1
        result = review_details(selected_plan(plan, groups, choices), http, can_return=True)
        if result is not None:
            return result


def review_details(plan, http=None, *, can_return=False):
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    reviewed = target(http, plan) if http is not None else None
    batch = reviewed[3] if reviewed and isinstance(plan, ChangePlan) else None
    root = tk.Tk()
    root.title("変更内容の確認  |  spsheet")
    ui.configure(root)
    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)
    heading = "変更内容を確認" if reviewed else "提案のプレビュー（未接続）"
    ttk.Label(frame, text=heading, style="Title.TLabel").pack(anchor="w")
    body = ttk.Frame(frame)
    body.pack(fill="both", expand=True, pady=14)
    details = tk.Text(body, width=84, height=20, font="TkTextFont", wrap="char",
                      relief="flat", background=ui.SUBTLE, foreground=ui.INK,
                      padx=12, pady=10, spacing3=5)
    scroll = ttk.Scrollbar(body, command=details.yview)
    details.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    details.pack(fill="both", expand=True)
    if reviewed:
        details.insert("end", f"接続先　{reviewed[0]}\n")
    details.insert("end", describe(plan, batch, reviewed[2]) if batch else plan.summary())
    details.configure(state="disabled")
    status = ttk.Label(frame, wraplength=560, text=(
        "新しいタブにピボットテーブルを作成します．既存タブは変更しません．\n"
        "分類に使う列の値と集計結果は，このファイルの閲覧者にも表示されます．"))
    if isinstance(plan, ChangePlan):
        notice = "提案のみを表示しています．変更前のセルは適用画面で確認できます．"
        if batch:
            notice = f"選択した変更をまとめて適用します．変更はファイルの共有相手にも反映されます．"
            if not batch.requests:
                notice = "入力内容が現在の値と同じです．変更はありません．"
            if batch.deletions:
                notice += " 削除を含みます．"
        status.configure(text=notice)
    status.pack(anchor="w", pady=(0, 16))
    footer = ttk.Frame(frame)
    footer.pack(fill="x")
    close = ttk.Button(footer, text="閉じる", command=root.destroy)
    close.pack(side="left")
    result = 1 if reviewed else 0

    def back():
        nonlocal result
        result = None
        root.destroy()

    if can_return:
        previous = ttk.Button(footer, text="選択に戻る", command=back)
        previous.pack(side="left", padx=8)

    def submit():
        if batch and (batch.deletions or batch.formulas or batch.rich):
            from tkinter import messagebox
            warning = []
            if batch.deletions:
                warning.append("次の削除・消去を実行します．")
                warning.extend(batch.deletions[:8])
                if len(batch.deletions) > 8:
                    warning.append(f"ほか {len(batch.deletions)-8} 件")
            if batch.rich:
                warning.append(f"変更する {len(batch.rich)} セルで部分書式・リンク・スマートチップが失われる可能性があります．")
            if batch.formulas:
                warning.append("数式により外部への通信やデータの参照が発生する場合があります．")
            if not messagebox.askyesno("変更の最終確認", "\n".join(warning + ["確認した変更を適用しますか？"]),
                                       parent=root, default="no", icon="warning"):
                return
        create.destroy()
        if can_return:
            previous.destroy()
        close.configure(state="disabled")
        status.configure(text="適用中です．このままお待ちください．")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        future = pool.submit(apply_once, http, plan, reviewed)
        root.after(50, finish, future)

    def finish(future):
        nonlocal result
        if not future.done():
            root.after(50, finish, future)
            return
        try:
            gid = future.result()
        except ReviewError as exc:
            status.configure(text=str(exc))
        except Exception:
            status.configure(text="適用結果を確認できません．再実行する前に対象ファイルを確認してください．")
        else:
            result = 0
            status.configure(text="変更を適用しました．シートを開いて結果を確認してください．")
            import webbrowser
            url = f"https://docs.google.com/spreadsheets/d/{plan.spreadsheet_id}/edit"
            if gid is not None:
                url += f"#gid={gid}"
            ttk.Button(footer, text="シートを開く", command=lambda: webbrowser.open(url),
                       style="Primary.TButton").pack(side="right")
        finally:
            root.protocol("WM_DELETE_WINDOW", root.destroy)
            close.configure(state="normal")

    if reviewed and (not batch or batch.requests):
        create = ttk.Button(footer, text="確認して適用" if batch else "確認してタブを追加", style="Primary.TButton", command=submit)
        create.pack(side="right")
    with ThreadPoolExecutor(max_workers=1) as pool:
        root.mainloop()
    return result


def writer():
    import gspread

    key = os.environ.get("SPSHEET_WRITE_KEY")
    if not key or not Path(key).is_absolute():
        raise ReviewError("書き込み専用環境で SPSHEET_WRITE_KEY に専用鍵の絶対パスを設定してください．")
    http = gspread.service_account(filename=key, scopes=[
        "https://www.googleapis.com/auth/spreadsheets"
    ]).http_client
    http.set_timeout((10, 60))
    return http


def choose_plan():
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    try:
        return filedialog.askopenfilename(parent=root, title="変更案を選択",
                                          filetypes=[("提案ファイル", "*.json")])
    finally:
        root.destroy()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-write", description="スプレッドシートの変更を提案・確認・適用します．")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="オフラインで変更案を保存")
    plan.add_argument("--changes", type=Path, help="汎用変更案のJSONファイル")
    pivot = plan.add_argument_group("ピボットテーブルの簡易作成（--changes を使わない場合）")
    pivot.add_argument("--id", dest="spreadsheet_id")
    pivot.add_argument("--source-id", type=int, help="元タブの数値ID")
    pivot.add_argument("--source", help="元タブの名前")
    pivot.add_argument("--range", dest="area", help="見出しを含む範囲（例 B1:F）")
    pivot.add_argument("--title", help="追加するタブの名前")
    pivot.add_argument("--purpose", help="作成目的")
    pivot.add_argument("--group", dest="groups", action="append", help="分類する列（複数可）")
    pivot.add_argument("--metric", dest="metrics", action="append", nargs=3,
                      metavar=("集計方法", "列", "表示名"), help=" / ".join(FUNCTIONS))
    plan.add_argument("-o", "--output", type=Path, required=True)
    commands.add_parser("review", help="提案だけをオフラインで確認").add_argument("file", type=Path)
    commands.add_parser("apply", help="人が接続先と提案を確認して適用").add_argument("file", type=Path, nargs="?")
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    try:
        if command == "plan":
            path = args.pop("output")
            source = args.pop("changes")
            if source:
                if any(v is not None for v in args.values()):
                    parser.error("--changes とピボットテーブルの引数は併用できません．")
                proposal = load_plan(source)
                if not isinstance(proposal, ChangePlan):
                    parser.error("changes を含む変更案を指定してください．")
            else:
                if any(v is None for v in args.values()):
                    parser.error("--changes またはピボットテーブルの全項目が必要です．")
                args["groups"] = tuple(args["groups"])
                args["metrics"] = tuple(map(tuple, args["metrics"]))
                proposal = Plan(**args)
            proposal.save(path)
            if isinstance(proposal, Plan):
                print(proposal.summary())
            print("提案を保存しました．シートには接続していません．")
            return 0
        path = args["file"]
        if path is None:
            try:
                selected = choose_plan()
            except Exception:
                parser.error("画面を開けません．デスクトップ環境で実行してください．")
            if not selected:
                return 1
            path = Path(selected)
        proposal = load_plan(path)
    except FileExistsError:
        parser.error("同名のファイルがあります．別の保存先を指定してください．")
    except OSError:
        parser.error("提案ファイルを読み書きできません．")
    except ValueError as exc:
        parser.error(str(exc))
    try:
        return review(proposal, writer() if command == "apply" else None)
    except ReviewError as exc:
        print(exc, file=sys.stderr)
    except Exception:
        print("確認画面を開けません．画面を表示できる環境で実行してください．適用時は認証設定と共有権限も確認してください．", file=sys.stderr)
    return 1
