"""Validate an on-demand read, check permission and report only committed results."""
import contextlib
import io
import sqlite3
import sys

from spsheet_core import access, google, projects
from spsheet_get import cell_exports, review_cells, structure

KINDS = ("structure", "header", "cells")


class Rejected(ValueError):
    pass


def parse(parser, argv):
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise Rejected("依頼の形式が不正です．")
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            return parser.parse_args(argv)
    except SystemExit:
        lines = errors.getvalue().strip().splitlines()
        raise Rejected("依頼の引数が不正です．" + (lines[-1] if lines else "")) from None


def read_request(kind, argv):
    """Return (spreadsheet ID, parsed request) for a structure, header or cells request."""
    if kind not in KINDS:
        raise Rejected("不明な依頼です．")
    if kind == "structure":
        args = parse(structure.build_parser("spsheet-read request structure"), argv)
        if args.header or args.follow_id or args.output or args.include_setting_values:
            raise Rejected("構造の依頼には案件名，ID，--reviewed-cells，--chunk-rows，--mask-ids だけを指定できます．")
        structure_paths(args)
        sid = args.spreadsheet_id
    else:
        parser = review_cells.build_parser(f"spsheet-read request {kind}")
        args = parse(parser, argv)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                args = review_cells.suggestion_from_args(parser, args, share=True)
        except SystemExit:
            raise Rejected("依頼の引数が不正です．範囲や理由の指定を確認してください．") from None
        sid = args.spreadsheet_id
        if not sid or not args.ranges:
            raise Rejected("スプレッドシートのIDと範囲（--suggest）を指定してください．")
        if kind == "header" and any(r.first_row != r.last_row for r in args.ranges):
            raise Rejected("見出し行の依頼では，各範囲を1行にしてください．複数行は cells で依頼します．")
    if not args.project:
        raise Rejected("--project で案件を指定してください．")
    if not structure.ID.fullmatch(sid):
        raise Rejected("スプレッドシートのIDを確認してください．")
    return sid, args


def structure_paths(args):
    try:
        if not args.project:
            return
        args.output = projects.json_path(args.project, "data", f"structure-{projects.timestamp()}.json")
        if args.reviewed_cells:
            args.reviewed_cells = cell_exports.shared_path(args.project, args.reviewed_cells)
    except (OSError, ValueError) as exc:
        raise Rejected(str(exc)) from None


def fetch_structure(args, *, check=None):
    reviewed = None
    if args.reviewed_cells:
        try:
            raw = cell_exports.read_shared(args.reviewed_cells, args.spreadsheet_id)
            reviewed = structure.parse_reviewed_cells(raw, args.spreadsheet_id)
        except ValueError as exc:
            raise Rejected(f"--reviewed-cells: {exc}") from None
    text, failed = structure.extract(google.reader(), args, reviewed)
    if check:
        check()
    path = args.output
    structure.save(path, text)
    status = f"構造を保存しました　{path.parent.name}/{path.name}"
    if failed:
        status += f"　参照先 {failed} 件は取得できませんでした"
    return {"ok": True, "status": status}


def _choose_structure_disclosure(project, spreadsheet_id, maximum):
    """Confirm this request and choose a disclosure level within the stored limit."""
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style

    root = tk.Tk()
    root.title("構造取得の確認  |  spsheet")
    review_style.configure(root)
    frame = ttk.Frame(root, padding=22)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="AIに渡す構造情報を確認", style="Title.TLabel").pack(anchor="w")
    ttk.Label(frame, text=f"案件　{project}\n対象ID　{spreadsheet_id}",
              style="Strong.TLabel", wraplength=560).pack(anchor="w", pady=(8, 12))
    choice = tk.StringVar(root, value="limited")
    ttk.Radiobutton(frame, text="限定　シート名，数式内の文字列，設定値を伏せる",
                    variable=choice, value="limited").pack(anchor="w")
    if maximum == "full":
        ttk.Radiobutton(frame, text="詳細　シート名，数式内の文字列，設定値も含める",
                        variable=choice, value="full").pack(anchor="w", pady=(6, 0))
    hint = "「限定」でもタブIDと数式中の数値は残ります．共有済みセルを取り込むと，そのシート名と共有した値も含まれます．"
    if maximum != "full":
        hint += " 詳細が必要な場合は管理画面で開示上限を変更できます．"
    ttk.Label(frame, text=hint,
              style="Hint.TLabel", wraplength=560).pack(anchor="w", pady=(10, 14))
    result = None

    def finish(accepted):
        nonlocal result
        if accepted:
            result = choice.get()
        root.destroy()

    buttons = ttk.Frame(frame)
    buttons.pack(fill="x")
    ttk.Button(buttons, text="今回は見送る", command=lambda: finish(False)).pack(side="left")
    ttk.Button(buttons, text="この範囲で取得", style="Primary.TButton",
               command=lambda: finish(True)).pack(side="right")
    root.protocol("WM_DELETE_WINDOW", lambda: finish(False))
    root.mainloop()
    return result


def _sheet_ids(client, suggestion):
    titles = {sheet.title: sheet.id for sheet in review_cells.fetch_sheets(client, suggestion.spreadsheet_id)}
    return [(titles.get(area.sheet), area) for area in suggestion.ranges]


def _review_cells(suggestion):
    import tkinter as tk

    root = tk.Tk()
    try:
        app = review_cells.CellReview(root, suggestion=suggestion, share=True)
        root.wait_window(root)
        if app.release is not None:
            return {"ok": True, "release": app.release}
        return {"ok": False, "status": "保存のみ" if app.saves else "見送り"}
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


def _perform(store, kind, args, mode):
    sid = args.spreadsheet_id

    def check():
        current = store.mode(sid, kind)
        if current == "禁止" or (mode == "許可" and current != mode):
            raise Rejected("許可が変更されたか期限が切れたため，取得を中止しました．")
        if kind == "structure" and getattr(args, "disclosure", "limited") == "full":
            current_limit = store.disclosure(sid)
            if current_limit != "full":
                raise Rejected("開示上限が変更されたため，詳細な構造の取得を中止しました．")

    if kind == "structure":
        maximum = store.disclosure(sid)
        if mode == "確認":
            args.disclosure = _choose_structure_disclosure(args.project.name, sid, maximum)
            if args.disclosure is None:
                return {"ok": False, "status": "見送り"}
        else:
            args.disclosure = maximum
        # AI request arguments never control whether setting help text is included.
        args.include_setting_values = False
        check()
        return fetch_structure(args, check=check)

    if kind == "header" and mode == "許可":
        client = google.reader()
        ranges = _sheet_ids(client, args)

        def included(gid, area):
            return gid is not None and store.allows_header(
                sid, gid, area.first_row, area.first_col, area.last_col)

        check()
        if all(included(gid, area) for gid, area in ranges):
            candidates = []
            seen = set()
            for gid, area in ranges:
                check()
                if not included(gid, area):
                    raise Rejected("見出しの許可範囲が変更されました．")
                for candidate in review_cells.fetch_candidates(client, sid, area, expected_gid=gid):
                    key = (candidate.sheet, candidate.cell)
                    if key not in seen:
                        seen.add(key)
                        candidates.append(candidate)
            payload = review_cells.approved_payload(sid, candidates, [True] * len(candidates))
            check()
            if not all(included(gid, area) for gid, area in ranges):
                raise Rejected("見出しの許可範囲が変更されました．")
            path = cell_exports.publish(args.project, payload, prefix="header")
            return {"ok": True, "status": f"見出し行 {len(payload['cells'])} セルを保存しました　shared/{path.name}"}

    check()
    result = _review_cells(args)
    if result["ok"]:
        check()
        payload, name = result["release"]
        if payload["spreadsheet_id"] != sid:
            raise Rejected("共有対象が依頼と一致しません．")
        try:
            path = cell_exports.publish(args.project, payload, name=name)
        except FileExistsError:
            raise Rejected("この名前は使用済みです．別のファイル名を指定してください．") from None
        return {"ok": True, "status": f"共有済み　shared/{path.name}　{len(payload['cells'])} セル"}
    return result


def execute(store, kind, args, *, report=print):
    sid = args.spreadsheet_id
    mode = store.mode(sid, kind)
    try:
        if mode == "禁止":
            result = {"ok": False, "status": "禁止"}
        else:
            result = _perform(store, kind, args, mode)
        status = "取得" if result["ok"] else result["status"]
    except Rejected as exc:
        result = {"ok": False, "status": str(exc)}
        status = "取得中止"
    except sqlite3.Error:
        raise
    except Exception as exc:
        access.record_error(exc)
        result = {"ok": False, "status": structure.describe_error(exc)}
        status = "取得失敗"
    try:
        store.log(sid, status, access.READS[kind])
    except sqlite3.Error:
        report("履歴を記録できませんでした．再依頼せず，保存結果を確認してください．", file=sys.stderr)
        return 3 if result["ok"] else 1
    report(result["status"], file=sys.stdout if result["ok"] else sys.stderr)
    return 0 if result["ok"] else 1


def run(kind, args):
    return access.run(lambda store: execute(store, kind, args))
