"""Validate an on-demand read, check permission and report only committed results."""
import contextlib
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
import sqlite3
import sys

from spsheet_core import access, google, projects
from spsheet_get import cell_args, cell_exports, gas, structure
from spsheet_core import outcome
from .grid_read import metadata_sheets, sheet_id
from .publication import Publication

KINDS = {
    "structure": "構造・数式・直接書式を取得し，案件の data/ に保存．引数は ID（URL不可） [--request-detail 理由] [--reviewed-cells ファイル名] [--format-range 範囲 | --no-formats]",
    "header": "許可範囲の見出し値を取得し，案件の shared/ に保存．引数は --id ID --suggest 範囲 [...]（照合は --verify ファイル名）",
    "cells": "人が共有を確定したセル値を shared/ に保存．引数は --id ID (--suggest 範囲 | --search-suggest RANGE MODE QUERY COLUMNS) [--reason 理由 ...]（照合は --verify ファイル名）",
    "gas": "人が配置したGASソースを隠蔽し，共有を確定した内容を sources/ に保存．引数は --id ID または --standalone [名前]．共有済みの照合は --verify を追加",
}


class Rejected(ValueError):
    def __init__(self, message, reason="request_invalid", stage="prepare"):
        super().__init__(message)
        self.reason, self.stage = reason, stage


def parse(parser, argv):
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise Rejected("依頼の形式が不正です．")
    errors = io.StringIO()
    try:
        with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(io.StringIO()):
            return parser.parse_args(argv)
    except SystemExit:
        diagnostic = errors.getvalue().strip()
        lines = diagnostic.splitlines()
        message = lines[-1] if lines else ""
        if any(arg.partition("=")[0] == "--search-suggest" for arg in argv):
            # A parser failure can include supplied tokens, including the search query.
            message = ("unrecognized arguments" if "unrecognized arguments" in diagnostic
                       else "--search-suggest の引数を確認してください．")
        raise Rejected("依頼の引数が不正です．" + message) from None


def request_parser(kind, prog="spsheet-read request"):
    prog = f"{prog} {kind}"
    if kind == "structure":
        parser = structure.build_parser(prog, delegated=True)
        parser.add_argument("--request-detail", metavar="理由", help="今回だけ詳細開示の確認を求める（200文字以内）")
    elif kind == "gas":
        parser = gas_parser(prog)
    else:
        parser = cell_args.build_parser(prog, kind=kind)
    parser.allow_abbrev = False
    parser.add_argument("--result-format", choices=("json",), help="機械可読の結果を1行で表示")
    return parser


def read_request(kind, argv):
    """Return (spreadsheet ID, parsed request) for a read request."""
    if kind not in KINDS:
        raise Rejected("不明な依頼です．")
    parser = request_parser(kind)
    args = parse(parser, argv)
    if kind == "structure":
        reason = args.request_detail
        if reason is not None and (not reason.strip() or len(reason) > 200 or not reason.isprintable()):
            raise Rejected("詳細開示の理由は改行のない1～200文字で指定してください．")
        if args.header or args.follow_id or args.output or args.include_setting_values:
            raise Rejected("構造の依頼には案件名，ID，--reviewed-cells，--chunk-rows，--mask-ids，--format-range，--no-formats，--request-detail だけを指定できます．")
        if getattr(args, "no_formats", False) and getattr(args, "format_range", []):
            raise Rejected("--no-formats と --format-range は同時に指定できません．")
        for raw in getattr(args, "format_range", []):
            try:
                structure.parse_format_range(raw)
            except ValueError as exc:
                raise Rejected(f"--format-range: {exc}") from None
        structure_paths(args)
        sid = args.spreadsheet_id
    elif kind == "gas":
        if len(args.spreadsheet_id or args.standalone) != 1:
            raise Rejected("--id または --standalone を一度だけ指定してください．")
        if args.spreadsheet_id is not None:
            args.spreadsheet_id = cell_args.extract_spreadsheet_id(args.spreadsheet_id[0])
            if args.spreadsheet_id is None:
                raise Rejected("スプレッドシートのIDを確認してください．")
        else:
            try:
                args.standalone = gas.standalone_label(args.standalone[0])
            except ValueError as exc:
                raise Rejected(str(exc)) from None
        sid = args.spreadsheet_id
    else:
        try:
            args = cell_args.suggestion_from_args(parser, args, share=True)
            if kind == "header" and args.save_as and not outcome.HEADER_NAME.fullmatch(args.save_as.name):
                raise cell_args.SuggestionError("--save-as を省くか，見出しの正規名を指定してください．")
        except cell_args.SuggestionError as exc:
            raise Rejected(str(exc)) from exc
        except OSError:
            raise Rejected("共有ファイルの保存先を確認してください．", "local_io") from None
        sid = args.spreadsheet_id
        if args.verify:
            if not sid:
                raise Rejected("スプレッドシートのIDを指定してください．")
        else:
            if not sid:
                raise Rejected("スプレッドシートのIDと範囲（--suggest）を指定してください．")
            if kind == "header" and not args.ranges:
                raise Rejected("スプレッドシートのIDと範囲（--suggest）を指定してください．")
            if kind == "cells" and not (args.ranges or args.search_suggestions):
                raise Rejected("スプレッドシートのIDと範囲（--suggest または --search-suggest）を指定してください．")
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
    projects.add_project_option(parser, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--id", dest="spreadsheet_id", action="append", metavar="ID_OR_URL",
                        help="GASが関連付けられたスプレッドシートのIDまたはURL")
    parser.add_argument("--verify", action="store_true", help="共有済みGASを実行側の記録と照合する")
    target.add_argument("--standalone", action="append", nargs="?", metavar="名前",
                        help="案件の独立型スクリプト．名前を付けると別の配置フォルダと共有先を使う")
    return parser


def structure_paths(args):
    try:
        if not args.project:
            return
        args.output = projects.json_path(args.project, "data", f"structure-{projects.timestamp()}.json")
        if args.reviewed_cells:
            args.reviewed_cells = cell_exports.shared_path(args.project, args.reviewed_cells)
    except ValueError as exc:
        raise Rejected(str(exc)) from None
    except OSError:
        raise Rejected("案件または共有ファイルの保存先を確認してください．", "local_io") from None


def fetch_structure(args, *, check=None, on_title=None, before_publish=None):
    reviewed = None
    reviewed_meta = None
    if args.reviewed_cells:
        try:
            _, _, doc = cell_exports.verify_shared(args.project, args.reviewed_cells.name,
                                                   args.spreadsheet_id, kind=None)
            reviewed = doc["cells"]
            reviewed_meta = {k: doc[k] for k in ("format_version", "historical", "observed_period", "pseudonymized") if doc.get(k) is not None}
        except ValueError:
            raise Rejected("共有済みセルを照合できませんでした．", "cells_release_mismatch", "revalidate") from None
    # The same labels as the project's shared Apps Script sources.
    args.pseudonyms = cell_exports.project_pseudonyms(args.project)
    titles = {}
    extract_kwargs = {"titles": titles}
    if reviewed_meta is not None:
        extract_kwargs["reviewed_meta"] = reviewed_meta
    text, failed = structure.extract(google.reader(), args, reviewed, **extract_kwargs)
    if check:
        check()
    path = args.output
    cell_exports.publish_bytes(path, text.encode("utf-8"), before_publish)
    try:
        cell_exports.save_index(args.project, args.pseudonyms)
    except Exception as exc:
        access.record_error(exc)
        return {"ok": False, "partial": True, "status": "構造は保存しましたが，仮名の索引を保存できたか確認できません．再送せず，保存結果と履歴を照合してください．"}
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
                                 reviewed_cells=None, allow_manage=False, auto_fetch_title=True, detail_reason=None):
    """Confirm a structure read, separating this-run level, stored limit and auto-read default."""
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import access_scopes, permissions as perm, review_style as ui

    auto_level = auto_level or "limited"
    from spsheet_core.task_shell import TaskReviewShell
    shell = TaskReviewShell()
    root = shell.root
    root.title("数式・設定の取得  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 720, 660, min_width=540, min_height=460)

    from spsheet_core import review_frame

    outer = ttk.Frame(root, padding=20)
    outer.pack(fill="both", expand=True)
    layout = review_frame.build(outer, "AIに渡す数式・設定を確認",
                                [(f"案件　{project}", "CardStrong.TLabel")], scroll=True)
    footer, frame, card, options = layout.footer, layout.body, layout.card, layout.options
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
    if detail_reason:
        ttk.Label(card, text=f"AIが今回だけ詳細を求める理由（AIの記述）　{detail_reason}",
                  wraplength=540).pack(anchor="w", pady=(4, 0))
    for label in card.winfo_children():
        ui.wrap_to(label, card, 28)

    # Disclosure level for THIS run (always allows choosing either limited or full)
    level_box = ttk.LabelFrame(frame, text="今回の取得でAIに渡す範囲", padding=(12, 8))
    level_box.pack(fill="x", pady=(0, 10))
    choice = tk.StringVar(root, value="limited")
    ttk.Radiobutton(
        level_box,
        text="限定（今回のみ）　シート名，数式内の文字列，設定値を伏せる",
        variable=choice, value="limited",
    ).pack(anchor="w")
    ttk.Radiobutton(
        level_box,
        text="詳細（今回のみ）　シート名，数式内の文字列，設定値も含める",
        variable=choice, value="full",
    ).pack(anchor="w", pady=(5, 0))

    banner = ttk.Frame(level_box, style="Card.TFrame", padding=(10, 6))
    banner.pack(fill="x", pady=(8, 0))
    banner_text = tk.StringVar(root)
    banner_label = ttk.Label(banner, textvariable=banner_text, style="CardHint.TLabel", wraplength=520)
    banner_label.pack(anchor="w")
    ui.wrap_to(banner_label, banner, 24)

    # Separate management-level policy controls (optional)
    update_limit_var = tk.BooleanVar(root, value=False)
    auto_grant_var = tk.StringVar(root, value="once")
    grant_duration_var = tk.StringVar(root, value="30日")
    auto_default_var = tk.StringVar(root, value="詳細" if auto_level == "full" else "限定")
    limit_check = None
    auto_default_combo = None
    grant_dur_combo = None

    toggle_row = ttk.Frame(options)
    toggle_row.pack(fill="x")
    if allow_manage:
        def toggle_policy():
            if policy_box.winfo_manager():
                policy_box.pack_forget()
            else:
                policy_box.pack(fill="x", pady=(6, 4), after=toggle_row)
            sync_ui()

        toggle = ttk.Button(toggle_row, command=toggle_policy)
        toggle.pack(side="left")
        policy_box = ttk.LabelFrame(options, text="このファイルの今後の設定", padding=(12, 8))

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
        ttk.Label(grant_row, text="自動取得の既定", style="Hint.TLabel").pack(side="left", padx=(10, 4))
        auto_default_combo = ttk.Combobox(
            grant_row, textvariable=auto_default_var, state="readonly", width=6,
            values=("限定", "詳細"),
        )
        auto_default_combo.pack(side="left")

    from spsheet_core.feedback import Feedback
    feedback = Feedback(options, toggle_parent=toggle_row)

    def sync_ui(*_args):
        selected = choice.get()
        if selected == "full":
            banner.configure(style="Warn.TFrame")
            banner_label.configure(style="Warn.TLabel")
            banner_text.set("人名やURLが式や設定に含まれていないか確認してください．")
        else:
            banner.configure(style="CardRow.TFrame")
            banner_label.configure(style="CardHint.TLabel")
            banner_text.set("式に直接書かれた数値とタブIDは残ります．")
        banner_text.set(banner_text.get() + (" 共有済みの値とシート名も含みます．" if reviewed_cells
                                            else " 通常のセル値は含みません．"))
        if limit_check is not None:
            if selected == "full" and maximum != "full":
                limit_check.configure(
                    text="次回以降の選択肢として，このファイルの開示上限も「詳細」に更新する",
                    state="normal",
                )
            elif selected == "limited" and maximum == "full":
                limit_check.configure(
                    text="このファイルの開示上限を「限定」に引き下げる（外したままなら上限「詳細」を維持）",
                    state="normal",
                )
            else:
                if update_limit_var.get():
                    update_limit_var.set(False)
                limit_check.configure(
                    text=f"管理上の開示上限は現在「{limit_label}」のまま維持します",
                    state="disabled",
                )
        if grant_dur_combo is not None and auto_default_combo is not None:
            allowing = auto_grant_var.get() == "allow"
            summary = []
            if update_limit_var.get():
                summary.append("上限を" + ("詳細" if selected == "full" else "限定") + "に変更")
            if allowing:
                summary.append(f"自動取得 {auto_default_var.get()}・{grant_duration_var.get()}")
            toggle.configure(text=("− " if policy_box.winfo_manager() else "＋ ") +
                             "次回以降の設定" + ("　" + " / ".join(summary) if summary else ""))
            grant_dur_combo.configure(state="readonly" if allowing else "disabled")
            future_limit = selected if update_limit_var.get() else maximum
            if not allowing:
                auto_default_combo.configure(state="disabled")
            elif future_limit != "full":
                if auto_default_var.get() != "限定":
                    auto_default_var.set("限定")
                auto_default_combo.configure(state="disabled")
            else:
                auto_default_combo.configure(state="readonly")

    def on_choice_change(*_args):
        if limit_check is not None:
            # A one-time disclosure exception must not silently become a saved limit.
            update_limit_var.set(False)
        sync_ui()

    choice.trace_add("write", on_choice_change)
    update_limit_var.trace_add("write", sync_ui)
    auto_grant_var.trace_add("write", sync_ui)
    grant_duration_var.trace_add("write", sync_ui)
    auto_default_var.trace_add("write", sync_ui)
    sync_ui()

    fetched_title = title
    if not title and auto_fetch_title:
        from .review_cells import ThreadWorker

        def show_title(result, error):
            nonlocal fetched_title
            if error is None and result[0]:
                fetched_title = result[0]
                title_var.set(f"ファイル名　{fetched_title}")
            else:
                title_var.set("ファイル名　（取得できませんでした）")

        ThreadWorker(root).submit(lambda: access_scopes.fetch_book_info(spreadsheet_id), show_title)

    result = None

    def finish(accepted=None):
        nonlocal result
        if not (feedback.discard() if accepted is None else feedback.commit()):
            return
        if accepted == "reject":
            result = {"rejected": True}
        elif accepted:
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
                "title": fetched_title,
            }
        root.destroy()

    review_frame.decisions(layout, on_decline=lambda: finish(False), on_reject=lambda: finish("reject"),
                           on_execute=lambda: finish(True), execute_label="取得する")
    root.bind("<Escape>", lambda _e: finish())
    root.protocol("WM_DELETE_WINDOW", finish)
    try:
        shell.wait()
        return result
    finally:
        shell.destroy()


def _sheet_ids(client, suggestion):
    from . import review_cells
    response = client.http_client.fetch_sheet_metadata(
        suggestion.spreadsheet_id, params={"fields": "spreadsheetId," + review_cells.SHEET_FIELDS})
    try:
        sheets = metadata_sheets(response, suggestion.spreadsheet_id)
    except ValueError:
        raise Rejected("見出しの取得元とタブを確認できません．", "observation_changed") from None
    grid_sheets = [(props["title"], sheet_id(props)) for sheet in sheets
                   if (props := sheet["properties"]).get("sheetType") == "GRID"]
    by_title = {title: gid for title, gid in grid_sheets}
    by_id = {gid: title for title, gid in grid_sheets}
    resolved = []
    for area in suggestion.ranges:
        if area.sheet_id is not None:
            title = by_id.get(area.sheet_id)
            if title is not None:
                resolved.append((area.sheet_id, replace(area, sheet=title)))
            else:
                resolved.append((None, area))
        else:
            gid = by_title.get(area.sheet)
            resolved.append((gid, replace(area, sheet_id=gid) if gid is not None else area))
    return resolved, grid_sheets


def _denied_cells(args, payload, denied, *, resolved_ranges=None):
    from .cell_selection import proposal_keys, split_cell, cell

    remaining = set(denied)
    if not remaining:
        return []
    ranges = resolved_ranges if resolved_ranges is not None else args.ranges
    sheet_to_id = {area.sheet: area.sheet_id for area in ranges if area.sheet and area.sheet_id is not None}
    remaining_ids = {(sheet_to_id[k[0]], k[1], k[2]) for k in remaining if k[0] in sheet_to_id}
    for item in payload["cells"]:
        row, col = split_cell(item["cell"])
        if (item["sheet"], row, col) in remaining:
            raise Rejected("共有と却下の座標が重複しています．")
        if "sheet_id" in item and (item["sheet_id"], row, col) in remaining_ids:
            raise Rejected("共有と却下の座標が重複しています．")
    result = []
    for i, area in enumerate(ranges, 1):
        for key in sorted(remaining & proposal_keys((area,))):
            result.append([i, cell(*key[1:])])
            remaining.remove(key)
    if remaining:
        raise Rejected("提案外の座標は却下できません．")
    return result


def _cell_counts(args, payload, *, resolved_ranges=None, skipped=None):
    from .cell_selection import proposal_keys, split_cell

    ranges = resolved_ranges if resolved_ranges is not None else args.ranges
    unselected = proposal_keys(ranges)
    proposed_count = len(unselected)
    id_to_sheet = {area.sheet_id: area.sheet for area in ranges if area.sheet and area.sheet_id is not None}
    # approved_payload supplies one entry per published coordinate. Keep only
    # the bounded proposal in memory, not a second copy of the full selection.
    for item in payload["cells"]:
        row, col = split_cell(item["cell"])
        sheet_key = id_to_sheet.get(item.get("sheet_id"), item["sheet"])
        unselected.discard((sheet_key, row, col))
        if item.get("sheet_id") not in id_to_sheet:
            unselected.discard((item["sheet"], row, col))
    if skipped is not None:
        from .cell_selection import cell
        for index, area in enumerate(ranges, 1):
            for key in sorted(unselected & proposal_keys((area,))):
                skipped.setdefault(key, [index, cell(*key[1:])])
    return {"selected_count": len(payload["cells"]), "unselected_count": len(unselected),
            "proposed_count": proposed_count}



def _publish_cells(args, payload, name, kind, publisher, *, automatic=False, resolved_ranges=None):
    if payload["spreadsheet_id"] != args.spreadsheet_id or not payload["cells"]:
        raise Rejected("共有できる見出しがありません．" if automatic else "共有対象が依頼と一致しません．")
    counts = _cell_counts(args, payload, resolved_ranges=resolved_ranges)
    try:
        path = cell_exports.publish(args.project, payload, name=name, prefix=kind, publisher=publisher)
    except FileExistsError:
        raise Rejected("この名前は使用済みです．別のファイル名を指定してください．") from None
    count = counts["selected_count"]
    text = (f"見出し行 {count} セルを保存しました　shared/{path.name}" if automatic
            else f"共有済み　shared/{path.name}　{count} セル")
    return {"ok": True, "status": text, **counts}


def _review_cells(suggestion, *, on_title=None, mask_sheet_names=False, pseudonyms_factory=None):
    from . import review_cells
    from spsheet_core.task_shell import TaskReviewShell

    shell = TaskReviewShell()
    root = shell.root
    try:
        app = review_cells.CellReview(root, suggestion=suggestion, share=True, on_title=on_title,
                                      mask_sheet_names=mask_sheet_names, pseudonyms_factory=pseudonyms_factory)
        root.wait_window(root)
        denied = getattr(app, "confirmed_denials", ())
        resolved_ranges = tuple(review_cells.resolve_range(area, app.sheets) or area
                                for area in app.active_suggestion().ranges)
        if app.release is not None:
            return {"ok": True, "release": app.release, "denied": denied, "resolved_ranges": resolved_ranges}
        if denied:
            return {"ok": False, "declined": True, "status": "見送り", "denied": denied, "resolved_ranges": resolved_ranges}
        failure = getattr(app, "load_failure_reason", None)
        if failure is not None and not app.saves:
            raise Rejected("セルを読み込めなかったため，共有は行っていません．", failure, "review")
        return {"ok": False, "declined": True, "status": "保存のみ" if app.saves else "見送り",
                "resolved_ranges": resolved_ranges}
    finally:
        shell.destroy()


class _FullBooks:
    """The spreadsheets whose stored disclosure limit is "full", read when asked."""

    def __init__(self, store):
        self.store = store
        self.versions = {}

    def __contains__(self, book):
        if not isinstance(book, str):
            return False
        snapshot = self.store.snapshot_policy(book)
        if snapshot.ceiling != "full":
            return False
        self.versions.setdefault(book, snapshot.book_rev)
        return True

    def check(self, books):
        if any(self.versions.get(book) != self.store.policy_revision(book) for book in books):
            raise Rejected("参照先の開示設定が変更されました．再確認してください．", "policy_changed")


def publish_gas(store, project, bundle, pseudonyms, *, publisher):
    """Share a confirmed bundle after rechecking every limit it relied on."""
    sid = bundle.spreadsheet_id
    books = set(bundle.revealed)
    if bundle.disclosure == "full" and sid is not None:
        books.add(sid)
    if any(store.disclosure(book) != "full" for book in books):
        raise Rejected("開示上限が変更されたため，詳細なGASソースの共有を中止しました．", "policy_changed")
    return gas.publish(project, bundle, pseudonyms, publisher=publisher)


def _perform(store, kind, args, mode, before_publish, policy):
    sid = args.spreadsheet_id
    require_stored_full = True

    def check():
        if policy and (store.policy_revision(sid) != policy.book_rev or store.global_revision() != policy.global_rev):
            raise Rejected("許可が変更されました．再確認してください．", "policy_changed")
        current = store.mode(sid, kind) if sid else "確認"
        if current == "禁止" or (mode == "許可" and current != mode):
            raise Rejected("許可が変更されたか期限が切れたため，取得を中止しました．", "policy_changed")
        if kind == "structure" and getattr(args, "disclosure", "limited") == "full" and require_stored_full:
            current_limit = store.disclosure(sid)
            if current_limit != "full":
                raise Rejected("開示上限が変更されたため，詳細な構造の取得を中止しました．", "policy_changed")

    def fence():
        check()
        if not policy and store.global_revision() != before_publish.basis["global_rev"]:
            raise Rejected("管理設定が変更されました．", "policy_changed")
        if kind == "gas":
            full_books.check(set(bundle.revealed) - {sid})

    # Verifying an earlier release discloses nothing new, so a rejection does not block it.
    if sid and kind in store.READ_VETOES and not getattr(args, "verify", False) and store.read_vetoed(sid, kind):
        raise Rejected("このファイルの取得は却下されています．管理画面で解除されるまで依頼できません．",
                       "vetoed", "admission")
    before_publish.check = fence
    before_publish.basis["global_rev"] = store.global_revision()
    if policy:
        before_publish.basis.update(book_rev=policy.book_rev, global_rev=policy.global_rev,
                                    checked_at=policy.checked_at, mode=mode)
    if kind == "structure":
        maximum = policy.ceiling
        auto_level = policy.auto
        deferred_grant = None
        deferred_auto = None
        detail_reason = getattr(args, "request_detail", None)
        confirmed = mode == "確認" or detail_reason is not None
        if confirmed:
            decision = _choose_structure_disclosure(
                args.project.name, sid, maximum, auto_level=auto_level, title=store.book_title(sid),
                reviewed_cells=args.reviewed_cells, allow_manage=not detail_reason, detail_reason=detail_reason)
            if decision is None:
                return {"ok": False, "declined": True, "status": "見送り"}
            if decision.get("rejected"):
                store.reject_read(sid, "structure")
                raise Rejected("却下されました．管理画面で解除されるまで同じ取得は依頼できません．", "vetoed", "review")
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
                updated = store.compare_update(sid, policy, {"disclosure"}, {}, disclosure=decision["update_limit"])
                if not isinstance(updated, access.PolicyUpdated):
                    raise Rejected("開示設定が変更されました．", "policy_changed")
                policy = updated.snapshot
            # Persist future auto-grants only after the structure read succeeds.
            before_publish.basis.update(book_rev=policy.book_rev)
            deferred_grant = decision.get("grant")
            deferred_auto = decision.get("auto_disclosure")
            require_stored_full = not one_time_full
        else:
            args.disclosure = auto_level
            require_stored_full = True
        before_publish.basis.update(disclosure=args.disclosure, confirmed=confirmed,
                                    detail_requested=detail_reason is not None)
        # AI request arguments never control whether setting help text is included.
        args.include_setting_values = False
        check()
        result = fetch_structure(args, check=check, on_title=lambda t: store.set_book_title(sid, t),
                                 before_publish=before_publish)
        if result["ok"] and (deferred_grant is not None or deferred_auto is not None):
            def save_grant():
                try:
                    check()
                    changes = {"structure": deferred_grant} if deferred_grant is not None else {}
                    dirty = {"rules.structure"} if changes else set()
                    if deferred_auto is not None:
                        dirty.add("auto_disclosure")
                    updated = store.compare_update(sid, policy, dirty, changes, auto_disclosure=deferred_auto)
                    return "saved" if isinstance(updated, access.PolicyUpdated) else "conflict"
                except Rejected:
                    return "conflict"
                except (sqlite3.Error, ValueError) as exc:
                    access.record_error(exc)
                    return "failed"

            result["save_grant"] = save_grant
        return result

    if kind == "gas":
        check()
        pseudonyms = cell_exports.project_pseudonyms(args.project)
        if args.verify:
            try:
                folder, raw, _ = gas.verified_contents(args.project, sid, pseudonyms, store=store,
                                                       standalone=args.standalone or gas.STANDALONE)
                check()
                locator = folder.absolute().relative_to(args.project.absolute()).as_posix()
                before_publish.ref = dict(project=args.project.name, scope="gas",
                                          locator=locator,
                                          sha256=hashlib.sha256(raw).hexdigest())
            except (OSError, ValueError) as exc:
                raise Rejected("GAS共有記録と照合できません．再公開せず管理者に照合を依頼してください．",
                               getattr(exc, "reason", "gas_release_mismatch"), "revalidate") from None
            return {"ok": True, "release_handle": folder.name,
                    "status": f"GAS共有記録と一致しました　{locator}/"}
        # Detail about any spreadsheet the script touches follows that spreadsheet's own limit.
        full_books = _FullBooks(store)

        def update_gas_disclosure(new_level):
            nonlocal policy
            if not sid:
                return False
            check()
            updated = store.compare_update(sid, policy, {"disclosure"}, {}, disclosure=new_level)
            if not isinstance(updated, access.PolicyUpdated):
                return False
            policy = updated.snapshot
            return True

        try:
            # Standalone disclosure is chosen for this review only. No stored grant or ceiling.
            bundle = gas.review(args.project, sid, policy.ceiling if sid is not None else "full", pseudonyms,
                                full_books, on_update_disclosure=update_gas_disclosure if sid is not None else None,
                                standalone=args.standalone or gas.STANDALONE)
        except gas.ReviewFailed:
            raise Rejected("GASの確認画面で処理を継続できませんでした．", "review_ui", "review") from None
        if bundle is None:
            return {"ok": False, "declined": True, "status": "見送り"}
        if bundle == gas.REJECTED:  # Offered only for a spreadsheet's script (sid is set).
            store.reject_read(sid, "gas")
            raise Rejected("却下されました．管理画面で解除されるまで同じ取得は依頼できません．", "vetoed", "review")
        if bundle.spreadsheet_id != sid or (sid is None and bundle.label != args.standalone):
            raise Rejected("確認したGASと依頼の対象が一致しません．", "gas_release_mismatch", "review")
        if policy:
            before_publish.basis.update(book_rev=policy.book_rev)
        before_publish.basis.update(references=full_books.versions)
        check()
        try:
            folder = publish_gas(store, args.project, bundle, pseudonyms, publisher=before_publish)
        except gas.PublicationRejected as exc:
            raise Rejected("GASの公開前に停止しました．旧版と公開先を確認してください．",
                           exc.reason, "publish") from None
        withheld = len(bundle.results) - len(bundle.shared)
        return {"ok": True, "release_handle": folder.name, "status": (
            f"GASソースを共有しました　{folder.absolute().relative_to(args.project.absolute()).as_posix()}/　{len(bundle.shared)} ファイル"
            + (f"（解析できず共有しなかったファイル {withheld} 件）" if withheld else ""))}

    if args.verify:
        check()
        try:
            path, digest, doc = cell_exports.verify_shared(args.project, args.verify, sid, kind=kind, store=store)
            check()
            locator = f"shared/{path.name}"
            before_publish.ref = dict(project=args.project.name, scope=kind, locator=locator, sha256=digest)
        except (OSError, ValueError, sqlite3.Error):
            raise Rejected("共有したセルを公開記録と照合できません．再公開せず，管理者に照合を依頼してください．",
                           "cells_release_mismatch", "revalidate") from None
        label = "見出し共有記録" if kind == "header" else "セル共有記録"
        return {"ok": True, "selected_count": len(doc["cells"]),
                "status": f"{label}と一致しました　{locator}　{len(doc['cells'])} セル"}

    mask_sheet_names = (policy.ceiling != "full") if policy else True

    header_name = args.save_as.name if kind == "header" and args.save_as else None
    if kind == "header" and mode == "許可" and not args.groups and not getattr(args, "mask_rules", ()):
        from . import review_cells
        client = google.reader()
        ranges, grid_sheets = _sheet_ids(client, args)

        def included(gid, area, headers):
            return gid is not None and store.allows_header(
                headers, gid, area.first_row, area.first_col, area.last_col)

        check()
        headers = store.headers(sid)
        if all(included(gid, area, headers) for gid, area in ranges):
            observed_from = datetime.now(timezone.utc).isoformat(timespec="seconds")
            candidates = []
            seen = set()
            for gid, area in ranges:
                check()
                if not included(gid, area, store.headers(sid)):
                    raise Rejected("見出しの許可範囲が変更されました．", "policy_changed")
                for candidate in review_cells.fetch_candidates(client, sid, area, expected_gid=gid,
                                                               epoch=before_publish.attempt):
                    key = (candidate.sheet, candidate.cell)
                    if key not in seen and candidate.value_type != "blank":
                        seen.add(key)
                        candidates.append(candidate)
            observed_to = datetime.now(timezone.utc).isoformat(timespec="seconds")
            check()
            headers = store.headers(sid)
            if not all(included(gid, area, headers) for gid, area in ranges):
                raise Rejected("見出しの許可範囲が変更されました．", "policy_changed")
            sheet_ids_map = {title: gid for title, gid in grid_sheets}
            sheet_labels = None
            pseudonyms = None
            if mask_sheet_names:
                pseudonyms = cell_exports.project_pseudonyms(args.project)
                pseudonyms.remember(sid, {
                    "sheets": [{"name": title, "sheet_id": gid} for title, gid in grid_sheets],
                    "named_ranges": [],
                })
                sheet_labels = {title: pseudonyms.sheet(sid, title) for title, _ in grid_sheets}
            payload = review_cells.approved_payload(
                sid, candidates,
                sheet_ids=sheet_ids_map,
                observed_from=observed_from,
                observed_to=observed_to,
                masked_info={},
                sheet_labels=sheet_labels,
            )
            resolved_areas = tuple(area for _, area in ranges)
            return _publish_cells(args, payload, header_name, kind, before_publish,
                                       automatic=True, resolved_ranges=resolved_areas)

    check()
    def pseudonyms_factory():
        return cell_exports.project_pseudonyms(args.project)

    result = _review_cells(args, on_title=lambda t: store.set_book_title(sid, t),
                           mask_sheet_names=mask_sheet_names, pseudonyms_factory=pseudonyms_factory)
    if result["ok"] or result.get("declined") or result.get("denied"):
        check()
        resolved_ranges = result.get("resolved_ranges")
        payload, name = result["release"] if result["ok"] else ({"cells": []}, None)
        denied = _denied_cells(args, payload, result.get("denied", ()), resolved_ranges=resolved_ranges)
        skipped = {}
        counts = _cell_counts(args, payload, resolved_ranges=resolved_ranges, skipped=skipped)
        if result["ok"]:
            result = _publish_cells(args, payload, name, kind, before_publish, resolved_ranges=resolved_ranges)
        else:
            result.update(counts)
        denied_pairs = set(map(tuple, denied))
        result["skipped_cells"] = [pair for pair in skipped.values() if tuple(pair) not in denied_pairs] or None
        if denied:
            result["denied_cells"] = denied
            result["status"] += "　却下（提案番号:セル） " + ", ".join(f"{i}:{a}" for i, a in denied)
    return result


def execute(store, kind, args, *, report=print):
    sid = args.spreadsheet_id
    # A standalone Apps Script belongs to no spreadsheet: every share is confirmed and none is prohibited per file.
    policy = store.snapshot_policy(sid) if sid else None
    mode = policy.mode(kind) if policy else "確認"
    book = sid or getattr(args, "standalone", None) or gas.STANDALONE
    attempt = store.create_attempt(book, "read", request_ref=outcome.request_ref.get())
    publication = Publication(store, attempt, args.project, kind)

    reason = stage = None
    try:
        if mode == "禁止":
            result = {"ok": False, "status": "禁止"}
            reason, stage = "forbidden", "admission"
        else:
            result = _perform(store, kind, args, mode, publication, policy)
        status = "取得" if result["ok"] else "索引未確定" if result.get("partial") else result["status"]
    except Exception as exc:
        explicitly_uncertain = isinstance(exc, gas.PublicationUncertain)
        uncertain = publication.exposure_started or explicitly_uncertain
        if uncertain or not isinstance(exc, Rejected):
            stage = "publish" if uncertain else "execute"
            access.record_error(exc, stage=stage, attempt_id=attempt)
        if publication.visible or uncertain:
            known = publication.visible and not explicitly_uncertain
            verdict = "published_unrecorded" if known else "publication_unknown"
            report("ファイルは公開先に保存済みです．再送せず，公開先の内容と履歴を照合してください．" if known else
                   "公開されたか確認できません．すでに共有先から読める可能性があります．再送せず，公開先と履歴を照合してください．", file=sys.stderr)
            return outcome.finish(outcome.Outcome(verdict, attempt_id=attempt, backend=kind,
                                                  reason=outcome.reason_for(exc),
                                                  stage="history" if known else "publish"))
        if isinstance(exc, Rejected):
            result, status = {"ok": False, "status": str(exc)}, "取得中止"
            reason, stage = exc.reason, exc.stage
        else:
            result, status = {"ok": False, "status": "取得できませんでした．接続と設定を確認してください．"}, "取得失敗"
            reason = outcome.reason_for(exc)
    is_verify = bool(getattr(args, "verify", False))
    verdict = "verified" if is_verify else "artifact_released"
    if not result["ok"]:
        verdict = "published_unrecorded" if result.get("partial") else "declined" if result.get("declined") else "rejected"
    if verdict != "rejected":
        reason = None
    if reason is not None:
        store.set_attempt_reason(attempt, reason, stage=stage)
        result["status"] += f"　理由: {outcome.REASONS[reason]}"
    state = {"published_unrecorded": "HISTORY_PENDING", "artifact_released": "PUBLISHED",
             "verified": "NOOP", "rejected": "ABORTED_PRE_SEND", "declined": "DECLINED"}[verdict]
    save_grant = result.get("save_grant")
    grant = "failed" if save_grant else "unchanged"
    try:
        verify_label = {"gas": "GAS共有記録の照合", "header": "見出し共有記録の照合", "cells": "セル共有記録の照合"}.get(kind, access.READS[kind])
        store.log(book, status, verify_label if is_verify else access.READS[kind], attempt_id=attempt)
        publication.complete(state, outcome.RESULTS[verdict][1])
    except sqlite3.Error as exc:
        access.record_error(exc, stage="history", attempt_id=attempt)
        reason, stage = "history_db", "history"
        report("履歴を記録できませんでした．再依頼せず，保存結果を確認してください．", file=sys.stderr)
        verdict = "published_unrecorded" if verdict in ("artifact_released", "published_unrecorded") else "unknown"
    else:
        if save_grant:
            grant = save_grant()
            if grant != "saved":
                result["status"] += "　今後の許可は未保存です．再送しないでください．"
        report(result["status"], file=sys.stdout if result["ok"] else sys.stderr)
    success = verdict in ("verified", "artifact_released")
    counts = {k: result[k] for k in ("selected_count", "unselected_count", "proposed_count") if k in result}
    try:
        result_code = outcome.Outcome(verdict, grant_result=grant, attempt_id=attempt, backend=kind,
                                      public_artifact_ref=publication.ref if success else None,
                                      release_handle=result.get("release_handle") if success else None,
                                      skipped_cells=result.get("skipped_cells") if verdict in ("artifact_released", "declined") else None,
                                      denied_cells=result.get("denied_cells") if verdict in ("artifact_released", "declined") else None,
                                      reason=reason, stage=stage, **counts)
    except ValueError:
        if not publication.visible or verdict != "artifact_released":
            raise
        # The confirmed receipt remains authoritative if the handoff cannot be encoded.
        result_code = outcome.Outcome(verdict, attempt_id=attempt, backend=kind, **counts)
        report("公開済みです．再送せず，履歴で公開記録を確認してください．", file=sys.stderr)
    return outcome.finish(result_code)


def run(kind, args):
    return access.run(lambda store: execute(store, kind, args))
