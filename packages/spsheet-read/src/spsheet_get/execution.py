"""Validate an on-demand read, check permission and report only committed results."""
import contextlib
import io
import sqlite3
import sys

from spsheet_core import access, google, projects
from spsheet_get import review_cells, structure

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
                args = review_cells.suggestion_from_args(parser, args)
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
            args.reviewed_cells = projects.json_path(args.project, "reviewed", args.reviewed_cells)
    except (OSError, ValueError) as exc:
        raise Rejected(str(exc)) from None


def fetch_structure(args, *, check=None):
    reviewed = None
    if args.reviewed_cells:
        try:
            reviewed = structure.load_reviewed_cells(args.reviewed_cells, args.spreadsheet_id)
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


def _confirm(title, message):
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        return messagebox.askyesno(title, message, parent=root, default="no")
    finally:
        root.destroy()


def _sheet_ids(client, suggestion):
    titles = {sheet.title: sheet.id for sheet in review_cells.fetch_sheets(client, suggestion.spreadsheet_id)}
    return [(titles.get(area.sheet), area) for area in suggestion.ranges]


def _review_cells(suggestion):
    import tkinter as tk

    root = tk.Tk()
    try:
        app = review_cells.CellReview(root, suggestion=suggestion, share=True)
        root.wait_window(root)
        shared = app.shared_path
        if shared is not None:
            return {"ok": True, "status": f"共有済み　reviewed/{shared.name}　{app.shared_cells} セル"}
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

    if kind == "structure":
        if mode == "確認" and not _confirm(
                "構造の取得", f"通常のセル値を除き，構造・数式・設定内の文字列を取得します．\n\n"
                f"案件　{args.project.name}\nID　{sid}\n\n今回の取得を許可しますか？"
                "\n継続して許可する場合は管理画面で設定できます．"):
            return {"ok": False, "status": "見送り"}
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
            for gid, area in ranges:
                check()
                if not included(gid, area):
                    raise Rejected("見出しの許可範囲が変更されました．")
                candidates.extend(review_cells.fetch_candidates(client, sid, area, expected_gid=gid))
            payload = review_cells.approved_payload(sid, candidates, [True] * len(candidates))
            path = projects.json_path(args.project, "reviewed", f"header-{projects.timestamp()}.json")
            check()
            if not all(included(gid, area) for gid, area in ranges):
                raise Rejected("見出しの許可範囲が変更されました．")
            review_cells.write_payload(path, payload)
            return {"ok": True, "status": f"見出し行 {len(payload['cells'])} セルを保存しました　reviewed/{path.name}"}

    check()
    result = _review_cells(args)
    if result["ok"]:
        check()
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
