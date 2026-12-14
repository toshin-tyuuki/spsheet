"""Validate an on-demand read, check permission and report only committed results."""
import contextlib
import io
import sqlite3
import sys

from spsheet_core import access, google, projects
from spsheet_get import cell_exports, gas, review_cells, structure

KINDS = {
    "structure": "構造と数式を取得し，案件の data/ に保存．引数は ID [--reviewed-cells ファイル名]",
    "header": "許可範囲の見出し値を取得し，案件の shared/ に保存．引数は --id ID --suggest 範囲 [...]",
    "cells": "人が共有を確定したセル値を shared/ に保存．引数は --id ID --suggest 範囲 [--reason 理由 ...]",
    "gas": "人が配置したGASソースを隠蔽し，共有を確定した内容を sources/ に保存．引数は --id ID または --standalone．共有済みの照合は --verify を追加",
}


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
    """Return (spreadsheet ID, parsed request) for a read request."""
    if kind not in KINDS:
        raise Rejected("不明な依頼です．")
    if kind == "structure":
        args = parse(structure.build_parser("spsheet-read request structure"), argv)
        if args.header or args.follow_id or args.output or args.include_setting_values:
            raise Rejected("構造の依頼には案件名，ID，--reviewed-cells，--chunk-rows，--mask-ids だけを指定できます．")
        structure_paths(args)
        sid = args.spreadsheet_id
    elif kind == "gas":
        args = parse(gas_parser("spsheet-read request gas"), argv)
        if args.spreadsheet_id is not None:
            args.spreadsheet_id = review_cells.extract_spreadsheet_id(args.spreadsheet_id)
            if args.spreadsheet_id is None:
                raise Rejected("スプレッドシートのIDを確認してください．")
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
    if sid is not None and not structure.ID.fullmatch(sid):
        raise Rejected("スプレッドシートのIDを確認してください．")
    return sid, args


def gas_parser(prog):
    import argparse

    parser = argparse.ArgumentParser(prog=prog, description="人が配置したGASソースを確認画面で隠蔽し，共有を確定した内容を案件の sources/ に保存します．")
    projects.add_project_option(parser)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--id", dest="spreadsheet_id", help="GASが関連付けられたスプレッドシートのIDまたはURL")
    parser.add_argument("--verify", action="store_true", help="共有済みGASを実行側の記録と照合する")
    target.add_argument("--standalone", action="store_true", help="案件の独立型スクリプト")
    return parser


def structure_paths(args):
    try:
        if not args.project:
            return
        args.output = projects.json_path(args.project, "data", f"structure-{projects.timestamp()}.json")
        if args.reviewed_cells:
            args.reviewed_cells = cell_exports.shared_path(args.project, args.reviewed_cells)
    except (OSError, ValueError) as exc:
        raise Rejected(str(exc)) from None


def fetch_structure(args, *, check=None, on_title=None):
    reviewed = None
    if args.reviewed_cells:
        try:
            raw = cell_exports.read_shared(args.reviewed_cells, args.spreadsheet_id)
            reviewed = structure.parse_reviewed_cells(raw, args.spreadsheet_id)
        except ValueError as exc:
            raise Rejected(f"--reviewed-cells: {exc}") from None
    # The same labels as the project's shared Apps Script sources.
    args.pseudonyms = cell_exports.project_pseudonyms(args.project)
    titles = {}
    text, failed = structure.extract(google.reader(), args, reviewed, titles=titles)
    if check:
        check()
    path = args.output
    structure.save(path, text)
    cell_exports.save_index(args.project, args.pseudonyms)
    title = titles.get(args.spreadsheet_id)
    if on_title and title:
        try:
            on_title(title)
        except Exception:
            pass
    try:
        # The person's drop folder for this spreadsheet's Apps Script, named after its title.
        gas.ensure_folder(args.project, args.spreadsheet_id, title)
    except (OSError, ValueError) as exc:
        access.record_error(exc)
    status = f"構造を保存しました　{path.parent.name}/{path.name}"
    if failed:
        status += f"　参照先 {failed} 件は取得できませんでした"
    return {"ok": True, "status": status}


def _choose_structure_disclosure(project, spreadsheet_id, maximum, *, auto_level=None, title="",
                                 reviewed_cells=None, allow_manage=False, auto_fetch_title=True):
    """Confirm a structure read, separating this-run level, stored limit and auto-read default."""
    import queue
    import threading
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import access_scopes, permissions as perm, review_style as ui

    auto_level = auto_level or maximum
    root = tk.Tk()
    root.title("構造取得の確認  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 720, 660, min_width=540, min_height=460)

    outer = ttk.Frame(root, padding=20)
    outer.pack(fill="both", expand=True)

    # Pack footer first so action buttons remain visible at minimum size.
    footer = ttk.Frame(outer)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    ui.divider(outer, side="bottom", pady=(8, 0))

    scroller = ui.ScrollableFrame(outer)
    scroller.pack(side="top", fill="both", expand=True)
    frame = scroller.inner

    ttk.Label(frame, text="AIに渡す構造情報を確認", style="Title.TLabel").pack(anchor="w")

    # Target summary card
    card = ttk.Frame(frame, style="Card.TFrame", padding=(12, 10))
    card.pack(fill="x", pady=(10, 12))
    ttk.Label(card, text=f"案件　{project}", style="CardStrong.TLabel", wraplength=540).pack(anchor="w")
    title_var = tk.StringVar(
        root,
        value=f"ファイル名　{title}" if title else (
            "ファイル名　読み込み中…" if auto_fetch_title else "ファイル名　（未取得）"
        ),
    )
    ttk.Label(card, textvariable=title_var, style="Card.TLabel", wraplength=540).pack(anchor="w", pady=(3, 0))
    ttk.Label(card, text=f"対象ID　{spreadsheet_id}", style="CardHint.TLabel", wraplength=540).pack(anchor="w", pady=(2, 0))
    if reviewed_cells:
        ttk.Label(card, text=f"結合する共有済みセル　{reviewed_cells.name}", style="CardHint.TLabel",
                  wraplength=540).pack(anchor="w", pady=(2, 0))
    limit_label = "詳細" if maximum == "full" else "限定"
    auto_label = "詳細" if auto_level == "full" else "限定"
    ttk.Label(
        card,
        text=f"現在の管理設定　開示上限：{limit_label}　／　自動取得時の既定：{auto_label}",
        style="CardHint.TLabel", wraplength=540,
    ).pack(anchor="w", pady=(4, 0))

    # Disclosure level for THIS run (always allows choosing either limited or full)
    level_box = ttk.LabelFrame(frame, text="今回の取得でAIに渡す範囲", padding=(12, 8))
    level_box.pack(fill="x", pady=(0, 10))
    choice = tk.StringVar(root, value="full" if maximum == "full" else "limited")
    ttk.Radiobutton(
        level_box,
        text="限定　シート名，数式内の文字列，設定値を伏せる",
        variable=choice, value="limited",
    ).pack(anchor="w")
    ttk.Radiobutton(
        level_box,
        text="詳細　シート名，数式内の文字列，設定値も含める",
        variable=choice, value="full",
    ).pack(anchor="w", pady=(5, 0))

    banner = ttk.Frame(level_box, style="Card.TFrame", padding=(10, 6))
    banner.pack(fill="x", pady=(8, 0))
    banner_text = tk.StringVar(root)
    banner_label = ttk.Label(banner, textvariable=banner_text, style="CardHint.TLabel", wraplength=520)
    banner_label.pack(anchor="w")

    # Separate management-level policy controls (optional)
    update_limit_var = tk.BooleanVar(root, value=False)
    auto_grant_var = tk.StringVar(root, value="once")
    grant_duration_var = tk.StringVar(root, value="30日")
    auto_default_var = tk.StringVar(root, value="詳細" if auto_level == "full" else "限定")
    limit_check = None
    auto_default_combo = None
    grant_dur_combo = None

    if allow_manage:
        policy_box = ttk.LabelFrame(frame, text="このファイルの今後の設定（任意）", padding=(12, 8))
        policy_box.pack(fill="x", pady=(0, 6))

        limit_check = ttk.Checkbutton(policy_box, variable=update_limit_var)
        limit_check.pack(anchor="w")

        ttk.Separator(policy_box, orient="horizontal").pack(fill="x", pady=8)
        ttk.Radiobutton(
            policy_box, variable=auto_grant_var, value="once",
            text="次回も毎回確認する（現在の設定を維持）",
        ).pack(anchor="w")
        grant_row = ttk.Frame(policy_box)
        grant_row.pack(fill="x", pady=(4, 0))
        ttk.Radiobutton(
            grant_row, variable=auto_grant_var, value="allow",
            text="今後の構造取得を自動で許可する",
        ).pack(side="left")
        ttk.Label(grant_row, text="期限", style="Hint.TLabel").pack(side="left", padx=(10, 4))
        grant_dur_combo = ttk.Combobox(
            grant_row, textvariable=grant_duration_var, state="readonly", width=8,
            values=tuple(perm.DURATIONS),
        )
        grant_dur_combo.pack(side="left")
        ttk.Label(grant_row, text="自動既定", style="Hint.TLabel").pack(side="left", padx=(10, 4))
        auto_default_combo = ttk.Combobox(
            grant_row, textvariable=auto_default_var, state="readonly", width=6,
            values=("限定", "詳細"),
        )
        auto_default_combo.pack(side="left")

    def sync_ui(*_args):
        selected = choice.get()
        if selected == "full":
            banner.configure(style="Warn.TFrame")
            banner_label.configure(style="Warn.TLabel")
            banner_text.set(
                "詳細開示ではシート名・数式内の文字列・設定値もAIに渡ります．"
                "通常のセル値は含みません．"
            )
        else:
            banner.configure(style="Card.TFrame")
            banner_label.configure(style="CardHint.TLabel")
            extra = "（管理上の開示上限「詳細」はそのまま維持され，次回も「詳細」を選べます）" if maximum == "full" else ""
            banner_text.set(
                "タブIDと数式中の数値は残ります．共有済みセルを取り込むと，そのシート名と共有した値も含まれます．" + extra
            )
        if limit_check is not None:
            if selected == "full" and maximum != "full":
                limit_check.configure(
                    text="このファイルの開示上限も「詳細」に更新する（外すと今回のみ詳細で取得）",
                    state="normal",
                )
            elif selected == "limited" and maximum == "full":
                limit_check.configure(
                    text="このファイルの開示上限を「限定」に引き下げる（外したままなら上限「詳細」を維持）",
                    state="normal",
                )
            else:
                update_limit_var.set(False)
                limit_check.configure(
                    text=f"管理上の開示上限は現在「{limit_label}」のまま維持します",
                    state="disabled",
                )
        if grant_dur_combo is not None and auto_default_combo is not None:
            allowing = auto_grant_var.get() == "allow"
            grant_dur_combo.configure(state="readonly" if allowing else "disabled")
            future_limit = selected if update_limit_var.get() else maximum
            if not allowing:
                auto_default_combo.configure(state="disabled")
            elif future_limit != "full":
                auto_default_var.set("限定")
                auto_default_combo.configure(state="disabled")
            else:
                auto_default_combo.configure(state="readonly")

    def on_choice_change(*_args):
        if limit_check is not None:
            # Raising limited -> full defaults to updating limit so next runs remember;
            # lowering full -> limited defaults to False so one limited read never locks out full.
            update_limit_var.set(choice.get() == "full" and maximum != "full")
        sync_ui()

    choice.trace_add("write", on_choice_change)
    update_limit_var.trace_add("write", sync_ui)
    auto_grant_var.trace_add("write", sync_ui)
    sync_ui()

    # Background lightweight title lookup so the user identifies the spreadsheet by name.
    fetched_title = [title]
    meta_queue = queue.Queue()
    poll_id = [None]

    def poll_title():
        if not root.winfo_exists():
            return
        try:
            loaded_title, err = meta_queue.get_nowait()
        except queue.Empty:
            poll_id[0] = root.after(80, poll_title)
            return
        if not err and loaded_title:
            fetched_title[0] = loaded_title
            title_var.set(f"ファイル名　{loaded_title}")
        else:
            title_var.set("ファイル名　（取得できませんでした）")

    if not title and auto_fetch_title:
        def fetch():
            try:
                loaded_title, _tabs = access_scopes.fetch_book_info(spreadsheet_id)
                meta_queue.put((loaded_title, None))
            except Exception as exc:
                meta_queue.put(("", exc))

        threading.Thread(target=fetch, daemon=True).start()
        poll_id[0] = root.after(80, poll_title)

    def _cancel_poll(event=None):
        if event is not None and event.widget is not root:
            return
        if poll_id[0] is not None:
            try:
                root.after_cancel(poll_id[0])
            except tk.TclError:
                pass
            poll_id[0] = None

    root.bind("<Destroy>", _cancel_poll, add="+")

    result = None

    def finish(accepted):
        nonlocal result
        _cancel_poll()
        if accepted:
            selected = choice.get()
            grant = None
            auto_pref = None
            update_limit = None
            if allow_manage:
                if update_limit_var.get() and selected != maximum:
                    update_limit = selected
                if auto_grant_var.get() == "allow":
                    grant = ("許可", perm.expiry(grant_duration_var.get()))
                    effective_limit = update_limit or maximum
                    auto_pref = "full" if (effective_limit == "full" and auto_default_var.get() == "詳細") else "limited"
            result = {
                "disclosure": selected,
                "update_limit": update_limit,
                "grant": grant,
                "auto_disclosure": auto_pref,
                "title": fetched_title[0],
            }
        root.destroy()

    ttk.Button(footer, text="今回は見送る", command=lambda: finish(False)).pack(side="left")
    ttk.Button(footer, text="この範囲で取得", style="Primary.TButton",
               command=lambda: finish(True)).pack(side="right")
    root.bind("<Escape>", lambda _e: finish(False))
    root.protocol("WM_DELETE_WINDOW", lambda: finish(False))
    root.mainloop()
    return result


_DEFAULT_STRUCTURE_DIALOG = _choose_structure_disclosure


def _sheet_ids(client, suggestion):
    titles = {sheet.title: sheet.id for sheet in review_cells.fetch_sheets(client, suggestion.spreadsheet_id)}
    return [(titles.get(area.sheet), area) for area in suggestion.ranges]


def _review_cells(suggestion, *, on_title=None):
    import inspect
    import tkinter as tk

    root = tk.Tk()
    try:
        kwargs = {"suggestion": suggestion, "share": True}
        if on_title is not None and "on_title" in inspect.signature(review_cells.CellReview).parameters:
            kwargs["on_title"] = on_title
        app = review_cells.CellReview(root, **kwargs)
        root.wait_window(root)
        if app.release is not None:
            return {"ok": True, "release": app.release}
        return {"ok": False, "status": "保存のみ" if app.saves else "見送り"}
    finally:
        try:
            root.destroy()
        except tk.TclError:
            pass


class _FullBooks:
    """The spreadsheets whose stored disclosure limit is "full", read when asked."""

    def __init__(self, store):
        self.store = store

    def __contains__(self, book):
        return isinstance(book, str) and self.store.disclosure(book) == "full"


def _perform(store, kind, args, mode):
    import inspect

    sid = args.spreadsheet_id
    require_stored_full = True

    def check():
        current = store.mode(sid, kind) if sid else "確認"
        if current == "禁止" or (mode == "許可" and current != mode):
            raise Rejected("許可が変更されたか期限が切れたため，取得を中止しました．")
        if kind == "structure" and getattr(args, "disclosure", "limited") == "full" and require_stored_full:
            current_limit = store.disclosure(sid)
            if current_limit != "full":
                raise Rejected("開示上限が変更されたため，詳細な構造の取得を中止しました．")

    if kind == "structure":
        maximum = store.disclosure(sid)
        auto_level = store.auto_disclosure(sid)
        deferred_grant = None
        deferred_auto = None
        if mode == "確認":
            if _choose_structure_disclosure is _DEFAULT_STRUCTURE_DIALOG:
                decision = _choose_structure_disclosure(
                    args.project.name, sid, maximum,
                    auto_level=auto_level,
                    title=store.book_title(sid),
                    reviewed_cells=args.reviewed_cells,
                    allow_manage=True,
                )
            else:
                decision = _choose_structure_disclosure(args.project.name, sid, maximum)
            if decision is None:
                return {"ok": False, "status": "見送り"}
            if isinstance(decision, str):
                decision = {"disclosure": decision, "update_limit": None, "grant": None,
                            "auto_disclosure": None, "title": ""}
            args.disclosure = decision["disclosure"]
            if decision.get("title"):
                store.set_book_title(sid, decision["title"])
            # Distinguish explicit one-time full approval (from limited limit without raising it)
            # from runs relying on a stored "full" limit (which must stop on concurrent downgrade).
            one_time_full = (
                args.disclosure == "full"
                and maximum != "full"
                and decision.get("update_limit") != "full"
            )
            # Check prohibitions before applying an explicit limit update.
            require_stored_full = False
            check()
            if decision.get("update_limit") is not None:
                store.update(sid, {}, disclosure=decision["update_limit"])
            # Persist future auto-grants only after the structure read succeeds.
            deferred_grant = decision.get("grant")
            deferred_auto = decision.get("auto_disclosure")
            require_stored_full = not one_time_full
        else:
            args.disclosure = auto_level
            require_stored_full = True
        # AI request arguments never control whether setting help text is included.
        args.include_setting_values = False
        check()
        result = fetch_structure(args, check=check, on_title=lambda t: store.set_book_title(sid, t))
        if result["ok"] and (deferred_grant is not None or deferred_auto is not None):
            try:
                check()
                changes = {"structure": deferred_grant} if deferred_grant is not None else {}
                store.update(sid, changes, auto_disclosure=deferred_auto)
            except (Rejected, sqlite3.Error, ValueError) as exc:
                if not isinstance(exc, Rejected):
                    access.record_error(exc)
        return result

    if kind == "gas":
        check()
        pseudonyms = cell_exports.project_pseudonyms(args.project)
        if args.verify:
            try:
                folder = gas.verify(args.project, sid, pseudonyms)
            except (OSError, ValueError):
                raise Rejected("GAS共有記録と照合できません．分析を中止し，再共有を依頼してください．") from None
            return {"ok": True, "status": f"GAS共有記録と一致しました　sources/{folder.parent.name}/gas/"}
        # Detail about any spreadsheet the script touches follows that spreadsheet's own limit.
        full_books = _FullBooks(store)

        def update_gas_disclosure(new_level):
            if not sid:
                return False
            check()
            store.update(sid, {}, disclosure=new_level)
            return True

        review_sig = inspect.signature(gas.review)
        if "on_update_disclosure" in review_sig.parameters:
            bundle = gas.review(
                args.project, sid, store.disclosure(sid) if sid else "limited",
                pseudonyms, full_books, on_update_disclosure=update_gas_disclosure,
            )
        else:
            bundle = gas.review(args.project, sid, store.disclosure(sid) if sid else "limited", pseudonyms, full_books)
        if bundle is None:
            return {"ok": False, "status": "見送り"}
        check()
        if bundle.disclosure == "full" and (not sid or store.disclosure(sid) != "full") or any(
                store.disclosure(book) != "full" for book in bundle.revealed):
            raise Rejected("開示上限が変更されたため，詳細なGASソースの共有を中止しました．")
        folder = gas.publish(args.project, bundle, pseudonyms)
        withheld = len(bundle.results) - len(bundle.shared)
        return {"ok": True, "status": (
            f"GASソースを共有しました　sources/{folder.parent.name}/gas/　{len(bundle.shared)} ファイル"
            + (f"（解析できず共有しなかったファイル {withheld} 件）" if withheld else ""))}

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
    if "on_title" in inspect.signature(_review_cells).parameters:
        result = _review_cells(args, on_title=lambda t: store.set_book_title(sid, t))
    else:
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
    # A standalone Apps Script belongs to no spreadsheet: every share is confirmed and none is prohibited per file.
    mode = store.mode(sid, kind) if sid else "確認"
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
        store.log(sid or gas.STANDALONE, status, access.READS[kind])
    except sqlite3.Error:
        report("履歴を記録できませんでした．再依頼せず，保存結果を確認してください．", file=sys.stderr)
        return 3 if result["ok"] else 1
    report(result["status"], file=sys.stdout if result["ok"] else sys.stderr)
    return 0 if result["ok"] else 1


def run(kind, args):
    return access.run(lambda store: execute(store, kind, args))
