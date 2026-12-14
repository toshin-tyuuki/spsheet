"""Offline planning and preview, checked execution and manual application."""
import argparse
from dataclasses import asdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import sys

from spsheet_core import access, projects
from .plan import FUNCTIONS, Plan
from .changes import (ChangePlan, ReviewError, Reviewed, SendRejected, approval_groups, compile_changes,
                      describe, destructive, load_plan, selected_plan, snapshot)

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
    return Reviewed(meta["properties"]["title"], source)


def send_batch(http, spreadsheet_id, body):
    try:
        http.batch_update(spreadsheet_id, body)
    except Exception as exc:
        from spsheet_core import google
        status = google.rejected_status(exc)
        if status is None:
            raise
        raise SendRejected(status) from None


def apply_once(http, plan, reviewed, *, before_send=None):
    reviewed = Reviewed.from_value(reviewed)
    if isinstance(plan, ChangePlan):
        if not reviewed.batch.requests:
            return None
        if Reviewed.from_value(target(http, plan)).state() != reviewed.state():
            raise ReviewError("確認後にファイルの構造か対象セルが変わったため，適用を中止しました．提案を開き直してください．")
        batch = reviewed.batch
        if before_send:
            before_send(plan, reviewed)
        send_batch(http, plan.spreadsheet_id, {"requests": batch.requests})
        return batch.gid
    if Reviewed.from_value(target(http, plan)) != reviewed:
        raise ReviewError("確認中にファイル名または元タブの構造が変わりました．")
    # Sheets rejects a colliding ID in addSheet, invalidating the entire batch.
    new_id = secrets.randbelow(2**31 - 1) + 1
    if before_send:
        before_send(plan, reviewed)
    send_batch(http, plan.spreadsheet_id, plan.batch(new_id))
    return new_id


def target_label(frame, plan, project):
    from tkinter import ttk

    label = f"案件　{project}\n" if project else ""
    ttk.Label(frame, text=label + f"対象ID　{plan.spreadsheet_id}", style="Strong.TLabel",
              wraplength=600).pack(anchor="w", pady=(6, 0))


def choose_changes(plan, groups, defaults, *, session=None, project=None):
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    root = tk.Tk()
    root.title("変更を選択  |  spsheet")
    ui.configure(root)
    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="適用する変更を選択", style="Title.TLabel").pack(anchor="w")
    target_label(frame, plan, project)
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
    ttk.Button(frame, text="今回は見送る" if session else "閉じる", command=root.destroy).pack(side="left")
    next_button = ttk.Button(frame, style="Primary.TButton", command=proceed)
    next_button.pack(side="right")
    refresh()
    if session:
        root.wait_window(root)
    else:
        root.mainloop()
    return result


def review(plan, http=None, *, session=None, project=None):
    options = {"session": session, "project": project}
    if not isinstance(plan, ChangePlan) or http is None:
        return review_details(plan, http, **options)
    groups = approval_groups(plan)
    choices = [not any(destructive(plan.changes[i]) for i in group) for group in groups]
    if choices == [True]:
        return review_details(plan, http, **options)
    while True:
        choices = choose_changes(plan, groups, choices, **options)
        if not choices:
            return 1
        result = review_details(selected_plan(plan, groups, choices), http, can_return=True, **options)
        if result is not None:
            return result


def review_details(plan, http=None, *, can_return=False, session=None, project=None):
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    if http is None:
        reviewed = None
    elif session and session.reviewed is not None and session.reviewed_plan is plan:
        reviewed = session.reviewed
    else:
        reviewed = target(http, plan)
    batch = reviewed.batch if reviewed else None
    root = tk.Tk()
    root.title("変更内容の確認  |  spsheet")
    ui.configure(root)
    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)
    heading = "変更内容を確認" if reviewed else "提案のプレビュー（未接続）"
    ttk.Label(frame, text=heading, style="Title.TLabel").pack(anchor="w")
    target_label(frame, plan, project)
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
        details.insert("end", f"接続先　{reviewed.title}\n")
    details.insert("end", describe(plan, batch, reviewed.previous, reviewed.removed) if batch else plan.summary())
    details.configure(state="disabled")
    status = ttk.Label(frame, wraplength=560, text=(
        "新しいタブにピボットテーブルを作成します．既存タブは変更しません．\n"
        "分類に使う列の値と集計結果は，このファイルの閲覧者にも表示されます．"))
    if isinstance(plan, ChangePlan):
        notice = "提案のみを表示しています．変更前のセルは適用画面で確認できます．"
        if batch:
            notice = "選択した変更をまとめて適用します．変更内容はファイルの共有相手にも表示されます．"
            if not batch.requests:
                notice = "入力内容が現在の値と同じです．変更はありません．"
            if batch.deletions:
                notice += " 削除を含みます．"
        status.configure(text=notice)
    status.pack(anchor="w", pady=(0, 16))
    if session and (not batch or batch.requests):
        session.options(frame, plan, reviewed)
    footer = ttk.Frame(frame)
    footer.pack(fill="x")
    close = ttk.Button(footer, text="今回は見送る" if session else "閉じる", command=root.destroy)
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
        close.configure(state="disabled", text="閉じる")
        status.configure(text="適用中です．このままお待ちください．")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        if session:
            session.freeze()
        future = pool.submit(apply_once, http, plan, reviewed,
                             before_send=session.before_send if session else None)
        root.after(50, finish, future)

    def finish(future):
        nonlocal result
        if not future.done():
            root.after(50, finish, future)
            return
        try:
            gid = future.result()
        except ReviewError as exc:
            if session and not session.submitted:
                session.error = str(exc)
            status.configure(text=str(exc))
        except SendRejected as exc:
            if session:
                session.rejected = exc
            status.configure(text=str(exc))
        except Exception as exc:
            access.record_error(exc)
            status.configure(text="適用結果を確認できません．再実行する前に対象ファイルを確認してください．")
        else:
            result = 0
            status.configure(text="変更を適用しました．シートを開いて結果を確認してください．")
            if session:
                try:
                    session.applied(gid)
                except Exception:
                    result = 3
                    status.configure(text="変更は適用済みです．履歴と許可の保存状態を確認してください．")
            import webbrowser
            url = f"https://docs.google.com/spreadsheets/d/{plan.spreadsheet_id}/edit"
            if gid is not None:
                url += f"#gid={gid}"
            ttk.Button(footer, text="シートを開く", command=lambda: webbrowser.open(url),
                       style="Primary.TButton").pack(side="right")
        finally:
            root.protocol("WM_DELETE_WINDOW", root.destroy)
            close.configure(state="normal", text="閉じる")

    if reviewed and (not batch or batch.requests):
        create = ttk.Button(footer, text="確認して適用" if batch else "確認してタブを追加", style="Primary.TButton", command=submit)
        create.pack(side="right")
    with ThreadPoolExecutor(max_workers=1) as pool:
        if session:
            root.wait_window(root)
        else:
            root.mainloop()
    return result


def writer():
    from spsheet_core import google
    return google.writer()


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


RETRY_ON_RECEIVER = ("再確認は受信側の端末で人が実行してください．"
                     "受信プロセスと同じフォルダで，受信方式の設定がない端末から spsheet-write retry を実行します．")


def send(proposal, *, require_review=False, project=None, retry=False):
    from spsheet_core import receiver

    if receiver.enabled():
        if retry:
            print(RETRY_ON_RECEIVER, file=sys.stderr)
            return 1
        return receiver.submit({"write": asdict(proposal), "review": require_review,
                                "project": project})
    return execute_local(proposal, require_review=require_review, project=project, retry=retry)


def execute_local(proposal, *, require_review, project, report=print, retry=False):
    from . import engine

    def execute(store):
        outcome = engine.process(store, proposal, writer, require_review=require_review,
                                 project=project, retry=retry)
        report(f"実行結果　{outcome}")
        if outcome in {"結果未確認", "送信中・結果未確認"}:
            return 3
        if outcome in {"自動適用", "確認して適用", "変更なし"}:
            return 0
        return 1

    return access.run(execute, store_class=engine.Store, report=report)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-write", description="スプレッドシートの変更を提案・確認・適用します．")
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="オフラインで変更案を保存")
    projects.add_project_option(plan)
    delivery = plan.add_mutually_exclusive_group()
    delivery.add_argument("--send", action="store_true", help="許可設定に従って変更案を実行する")
    delivery.add_argument("--send-for-review", action="store_true", help="許可済みでも今回の確認を求めて実行する")
    plan.add_argument("--changes", help="汎用変更案のJSONファイル")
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
    plan.add_argument("-o", "--output", required=True)
    commands.add_parser("review", help="提案だけをオフラインで確認").add_argument("file", type=Path)
    commands.add_parser("apply", help="人が接続先と提案を確認して適用").add_argument("file", type=Path, nargs="?")
    commands.add_parser("retry", help="見送り・禁止・適用前停止となった提案を人が再確認").add_argument("file", type=Path)
    args = vars(parser.parse_args(argv))
    command = args.pop("command")
    try:
        if command == "plan":
            path = args.pop("output")
            require_review = args.pop("send_for_review")
            sending = args.pop("send") or require_review
            source = args.pop("changes")
            project = args.pop("project")
            if project:
                path = projects.json_path(project, "changes", path)
                if source:
                    source = projects.json_path(project, "changes", source)
            else:
                path = Path(path)
                if source:
                    source = Path(source)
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
            else:
                count = sum(destructive(item) for item in proposal.changes)
                print(f"変更案 {len(proposal.changes)} 件（削除・消去を含む操作 {count} 件）")
            print(f"提案の保存先　{path.resolve()}")
        else:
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
    if command == "plan":
        if sending:
            return send(proposal, require_review=require_review,
                        project=project.name if project else None)
        print("シートには未接続・未適用です．")
        print("人がターミナルで次のコマンドを実行し，提案ファイルを選んでください．")
        print("uv run --locked --no-sync spsheet-write apply")
        return 0
    if command == "apply":
        return send(proposal, require_review=True, project=projects.proposal_project(path))
    if command == "retry":
        return send(proposal, require_review=True, project=projects.proposal_project(path), retry=True)
    try:
        return review(proposal, None, project=projects.proposal_project(path))
    except ReviewError as exc:
        print(exc, file=sys.stderr)
    except Exception:
        print("確認画面を開けません．画面を表示できる環境で実行してください．", file=sys.stderr)
    return 1
