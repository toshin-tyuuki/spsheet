"""Validate an on-demand read, check permission and report only committed results."""

import contextlib
import hashlib
import io
import sqlite3
import sys
from dataclasses import replace
from datetime import datetime, timezone

from spsheet_core import access, google, outcome, projects
from spsheet_core.google import metadata_sheets

from spsheet_get import cell_args, cell_exports, gas, gas_records, gas_redact, structure

from .cell_fetch import SHEET_FIELDS, fetch_candidates
from .cell_selection import approved_payload
from .grid_read import sheet_id
from .publication import Publication
from .sign_in_review import approve_sign_in
from .structure_disclosure import _choose_structure_disclosure

KINDS = {
    "structure": "構造・数式・直接書式を取得し，案件の data/ に保存．引数は ID（URL不可） [--reason 理由] [--request-detail] [--reviewed-cells ファイル名] [--format-range 範囲 | --no-formats]",
    "header": "許可範囲の指定行の値を取得し，案件の shared/ に保存．引数は --id ID --suggest 範囲 [...]（照合は --verify ファイル名）",
    "cells": "人が共有を確定したセル値を shared/ に保存．引数は --id ID (--suggest 範囲 | --search-suggest RANGE MODE QUERY COLUMNS) [--reason 理由 ...]（照合は --verify ファイル名）",
    "gas": "人が配置したGASソースを伏せ，共有を確定した内容を sources/ に保存．引数は --id ID または --standalone [名前] [--reason 理由]．共有済みの照合は --verify を追加",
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
            message = (
                "unrecognized arguments"
                if "unrecognized arguments" in diagnostic
                else "--search-suggest の引数を確認してください．"
            )
        raise Rejected("依頼の引数が不正です．" + message) from None


def _validate_reason(reason, option="--reason"):
    if reason is not None and (not reason.strip() or len(reason) > cell_args.MAX_REASON or not reason.isprintable()):
        raise Rejected(f"{option} は改行のない1～{cell_args.MAX_REASON}文字で指定してください．")


def request_parser(kind, prog="spsheet-read request"):
    prog = f"{prog} {kind}"
    if kind == "structure":
        parser = structure.build_parser(prog, delegated=True)
        parser.add_argument("--reason", metavar="理由", help=f"構造を取得する理由（{cell_args.MAX_REASON}文字以内）")
        parser.add_argument(
            "--request-detail",
            action="store_true",
            help="今回だけ「シート名や文字も共有する」確認を求める（--reason が必須）",
        )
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
        _validate_reason(args.reason)
        if args.request_detail and args.reason is None:
            raise Rejected("--request-detail には --reason で理由を指定してください．")
        if args.header or args.follow_id or args.output or args.include_setting_values:
            raise Rejected(
                "構造の依頼には案件名，ID，--reviewed-cells，--chunk-rows，--mask-ids，--format-range，--no-formats，--reason，--request-detail だけを指定できます．"
            )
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
        _validate_reason(args.reason)
        if args.verify and args.reason is not None:
            raise Rejected("--verify と --reason は同時に指定できません．")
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
                raise cell_args.SuggestionError(
                    "--save-as を省くか，指定した行の共有ファイルの正規名を指定してください．"
                )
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
                raise Rejected("指定した行の値の依頼では，各範囲を1行にしてください．複数行は cells で依頼します．")
    if not args.project:
        raise Rejected("--project で案件を指定してください．")
    if sid is not None and not structure.ID.fullmatch(sid):
        raise Rejected("スプレッドシートのIDを確認してください．")
    return sid, args


def gas_parser(prog):
    import argparse

    parser = argparse.ArgumentParser(
        prog=prog,
        description="人が配置したGASソースを確認画面で伏せ，共有を確定した内容を案件の sources/ に保存します．",
    )
    projects.add_project_option(parser, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--id",
        dest="spreadsheet_id",
        action="append",
        metavar="ID_OR_URL",
        help="GASが関連付けられたスプレッドシートのIDまたはURL",
    )
    parser.add_argument("--verify", action="store_true", help="共有済みGASを実行側の記録と照合する")
    parser.add_argument(
        "--reason", metavar="理由", help=f"GASソースの共有を確認する理由（{cell_args.MAX_REASON}文字以内）"
    )
    target.add_argument(
        "--standalone",
        action="append",
        nargs="?",
        metavar="名前",
        help="案件の独立型スクリプト．名前を付けると別の配置フォルダと共有先を使う",
    )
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


def fetch_structure(args, *, connect, check=None, on_title=None, before_publish=None):
    reviewed = None
    reviewed_meta = None
    if args.reviewed_cells:
        try:
            _, _, doc = cell_exports.verify_shared(
                args.project, args.reviewed_cells.name, args.spreadsheet_id, kind=None
            )
            reviewed = doc["cells"]
            reviewed_meta = {
                k: doc[k]
                for k in ("format_version", "historical", "observed_period", "pseudonymized")
                if doc.get(k) is not None
            }
        except ValueError:
            raise Rejected("共有済みセルを照合できませんでした．", "cells_release_mismatch", "revalidate") from None
    # The same labels as the project's shared Apps Script sources.
    args.pseudonyms = cell_exports.project_pseudonyms(args.project)
    titles = {}
    extract_kwargs = {"titles": titles}
    if reviewed_meta is not None:
        extract_kwargs["reviewed_meta"] = reviewed_meta
    text, failed = structure.extract(connect(), args, reviewed, **extract_kwargs)
    if check:
        check()
    path = args.output
    cell_exports.publish_bytes(path, text.encode("utf-8"), before_publish)
    try:
        cell_exports.save_index(args.project, args.pseudonyms)
    except Exception as exc:
        access.record_error(exc)
        return {
            "ok": False,
            "partial": True,
            "status": "構造は保存しましたが，仮名の索引を保存できたか確認できません．再送せず，保存結果と履歴を照合してください．",
        }
    title = titles.get(args.spreadsheet_id)
    if on_title and title:
        try:
            on_title(title)
        except Exception:
            pass
    try:
        # The person's drop folder for this spreadsheet's Apps Script, named after its title.
        gas.ensure_folder(args.project, args.spreadsheet_id, title)
        folder_problem = ""
    except (OSError, ValueError) as exc:
        access.record_error(exc)
        folder_problem = (
            "　" + outcome.REASONS[exc.reason]
            if isinstance(exc, gas_records.RecordRefused)
            else "　GASの配置フォルダは準備できませんでした"
        )
    status = f"構造を保存しました　{path.parent.name}/{path.name}{folder_problem}"
    if failed:
        status += f"　参照先 {failed} 件は取得できませんでした"
    return {"ok": True, "status": status}


def _sheet_ids(client, suggestion):
    response = client.http_client.fetch_sheet_metadata(
        suggestion.spreadsheet_id, params={"fields": "spreadsheetId," + SHEET_FIELDS}
    )
    try:
        sheets = metadata_sheets(response, suggestion.spreadsheet_id)
    except ValueError:
        raise Rejected("指定行の取得元とタブを確認できません．", "observation_changed") from None
    grid_sheets = [
        (props["title"], sheet_id(props))
        for sheet in sheets
        if (props := sheet["properties"]).get("sheetType") == "GRID"
    ]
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
    from .cell_selection import cell, proposal_keys, split_cell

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
    return {
        "selected_count": len(payload["cells"]),
        "unselected_count": len(unselected),
        "proposed_count": proposed_count,
    }


def _publish_cells(args, payload, name, kind, publisher, *, automatic=False, resolved_ranges=None):
    if payload["spreadsheet_id"] != args.spreadsheet_id or not payload["cells"]:
        raise Rejected("共有できる指定行の値がありません．" if automatic else "共有対象が依頼と一致しません．")
    counts = _cell_counts(args, payload, resolved_ranges=resolved_ranges)
    try:
        path = cell_exports.publish(args.project, payload, name=name, prefix=kind, publisher=publisher)
    except FileExistsError:
        raise Rejected("この名前は使用済みです．別のファイル名を指定してください．") from None
    count = counts["selected_count"]
    text = (
        f"指定行の値 {count} セルを保存しました　shared/{path.name}"
        if automatic
        else f"共有済み　shared/{path.name}　{count} セル"
    )
    return {"ok": True, "status": text, **counts}


def _sign_in_to_offer(sid):
    """The person's inventory sign-in when the service account may not read the file, else None."""
    saved = google.inventory_sign_in()
    if saved is None:
        return None
    try:
        google.reader().http_client.fetch_sheet_metadata(sid, params={"fields": "spreadsheetId"})
    except FileNotFoundError:  # no service account key
        return saved
    except Exception as exc:
        if google.grid_error_status(exc) in (403, 404):
            return saved
        raise  # already retried; reading again would only repeat the wait
    return None


def _review_cells(
    suggestion,
    *,
    connect,
    on_title=None,
    mask_sheet_names=False,
    pseudonyms_factory=None,
    sheet_name_choice=False,
):
    from spsheet_core.task_shell import TaskReviewShell

    from . import review_cells
    from .cell_selection import resolve_range

    shell = TaskReviewShell()
    root = shell.root
    try:
        app = review_cells.CellReview(
            root,
            suggestion=suggestion,
            share=True,
            client_factory=connect,
            on_title=on_title,
            mask_sheet_names=mask_sheet_names,
            pseudonyms_factory=pseudonyms_factory,
            sheet_name_choice=sheet_name_choice,
        )
        root.wait_window(root)
        denied = getattr(app, "confirmed_denials", ())
        resolved_ranges = tuple(resolve_range(area, app.sheets) or area for area in app.active_suggestion().ranges)
        if app.release is not None:
            return {"ok": True, "release": app.release, "denied": denied, "resolved_ranges": resolved_ranges}
        if denied:
            return {
                "ok": False,
                "declined": True,
                "status": "見送り",
                "denied": denied,
                "resolved_ranges": resolved_ranges,
            }
        failure = getattr(app, "load_failure_reason", None)
        if failure is not None and not app.saves:
            raise Rejected("セルを読み込めなかったため，共有は行っていません．", failure, "review")
        return {
            "ok": False,
            "declined": True,
            "status": "保存のみ" if app.saves else "見送り",
            "resolved_ranges": resolved_ranges,
        }
    finally:
        shell.destroy()


def _perform(store, kind, args, mode, before_publish, policy):
    sid = args.spreadsheet_id
    real_header_names = False

    def allow_header_names():
        return store.mode(sid, "structure") == "許可" and store.auto_disclosure(sid) == "full"

    def check():
        if policy and (store.policy_revision(sid) != policy.book_rev or store.global_revision() != policy.global_rev):
            raise Rejected("許可が変更されました．再確認してください．", "policy_changed")
        current = store.mode(sid, kind) if sid else "確認"
        # Verifying an existing share discloses nothing new, so even a 禁止
        # setting does not block it; new acquisition and sharing stay blocked.
        if current == "禁止":
            if not getattr(args, "verify", False):
                raise Rejected("許可が変更されたか期限が切れたため，取得を中止しました．", "policy_changed")
        elif mode == "許可" and current != mode:
            raise Rejected("許可が変更されたか期限が切れたため，取得を中止しました．", "policy_changed")

    def fence():
        check()
        if real_header_names and not allow_header_names():
            raise Rejected("タブ名の開示許可が変更されたか期限が切れたため，共有を中止しました．", "policy_changed")
        if not policy and store.global_revision() != before_publish.basis["global_rev"]:
            raise Rejected("管理設定が変更されました．", "policy_changed")
        if kind == "gas" and references.changed(set(bundle.disclosed_books()) - {sid}):
            raise Rejected("参照先のAIに渡す範囲の設定が変更されました．再確認してください．", "policy_changed")

    # Verifying an earlier release discloses nothing new, so a rejection does not block it.
    if sid and kind in store.READ_VETOES and not getattr(args, "verify", False) and store.read_vetoed(sid, kind):
        raise Rejected(
            "このファイルの取得は却下されています．管理画面で解除されるまで依頼できません．", "vetoed", "admission"
        )
    before_publish.check = fence
    before_publish.basis["global_rev"] = store.global_revision()
    if policy:
        before_publish.basis.update(
            book_rev=policy.book_rev, global_rev=policy.global_rev, checked_at=policy.checked_at, mode=mode
        )
    connect = google.reader
    sign_in = None if kind == "gas" or getattr(args, "verify", False) else _sign_in_to_offer(sid)
    if sign_in is not None:
        # Asked every time, whatever the stored permissions say. Nothing uses the sign-in before the answer.
        if not approve_sign_in(
            args.project.name,
            sid,
            kind=kind,
            title=store.book_title(sid),
            reason=args.reason,
            purpose=getattr(args, "purpose", ""),
        ):
            return {"ok": False, "declined": True, "status": "見送り"}
        before_publish.signed_in = True
        check()
        # One client for the whole request: the approved account cannot change halfway.
        client = google.signed_in_reader(sign_in)

        def connect():
            return client

        found = client.http_client.fetch_sheet_metadata(sid, params={"fields": "spreadsheetId,properties.title"})
        title = (found.get("properties") or {}).get("title")
        if isinstance(title, str) and title:
            store.set_book_title(sid, title)
    if kind == "structure":
        auto_level = policy.auto
        deferred_grant = None
        deferred_auto = None
        reason = getattr(args, "reason", None)
        detail_requested = bool(getattr(args, "request_detail", False))
        confirmed = mode == "確認" or detail_requested
        if confirmed:
            stored, expires = policy.rule_map().get("structure", ("確認", 0))
            decision = _choose_structure_disclosure(
                args.project.name,
                sid,
                auto_level=auto_level,
                title=store.book_title(sid),
                reviewed_cells=args.reviewed_cells,
                allow_manage=not detail_requested,
                reason=reason,
                detail_requested=detail_requested,
                auto_fetch_title=sign_in is None,  # that lookup uses the service account
                granted=expires if stored == "許可" and (not expires or expires > policy.checked_at) else None,
            )
            if decision is None:
                return {"ok": False, "declined": True, "status": "見送り"}
            if decision.get("rejected"):
                store.reject_read(sid, "structure")
                raise Rejected("却下されました．管理画面で解除されるまで同じ取得は依頼できません．", "vetoed", "review")
            # The choice applies to this read only. Stored settings change only through an
            # explicit future grant, persisted below after the read succeeds.
            args.disclosure = decision["disclosure"]
            if decision.get("title"):
                store.set_book_title(sid, decision["title"])
            check()
            before_publish.basis.update(book_rev=policy.book_rev)
            deferred_grant = decision.get("grant")
            deferred_auto = decision.get("auto_disclosure")
        else:
            args.disclosure = auto_level
        before_publish.basis.update(disclosure=args.disclosure, confirmed=confirmed, detail_requested=detail_requested)
        # AI request arguments never control whether setting help text is included.
        args.include_setting_values = False
        check()
        result = fetch_structure(
            args,
            connect=connect,
            check=check,
            on_title=lambda t: store.set_book_title(sid, t),
            before_publish=before_publish,
        )
        if result["ok"] and (deferred_grant is not None or deferred_auto is not None):

            def save_grant():
                try:
                    check()
                    updated = store.compare_update(
                        sid,
                        policy,
                        rules={"structure": deferred_grant} if deferred_grant is not None else None,
                        auto_disclosure=deferred_auto,
                    )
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
        if args.verify:
            # Verification registers nothing: an unshared project simply has no
            # release to verify, and no home, registry, key or marker is created.
            try:
                pseudonyms = cell_exports.project_pseudonyms(args.project, create=False)
                folder, raw, _ = gas.verified_contents(
                    args.project, sid, pseudonyms, store=store, standalone=args.standalone or gas.STANDALONE
                )
                check()
                locator = folder.absolute().relative_to(args.project.absolute()).as_posix()
                before_publish.ref = dict(
                    project=args.project.name, scope="gas", locator=locator, sha256=hashlib.sha256(raw).hexdigest()
                )
            except (OSError, ValueError) as exc:
                raise Rejected(
                    "GAS共有記録と照合できません．再共有せず管理者に照合を依頼してください．",
                    getattr(exc, "reason", "gas_release_mismatch"),
                    "revalidate",
                ) from None
            return {"ok": True, "release_handle": folder.name, "status": f"GAS共有記録と一致しました　{locator}/"}
        # Referenced spreadsheets stay pseudonyms unless the person selects them in the
        # preview, for this share only. The bound book's detail follows the preview's own
        # choice. The selection (SelectedBooks) only decides disclosure; prepare hands
        # its revision sink to the context, which observes a book when it is actually
        # shown, and the fence compares only the set the finished bundle discloses.
        pseudonyms = cell_exports.project_pseudonyms(args.project)
        references = gas_redact.BookRevisions(store)
        selected_books = gas_redact.SelectedBooks({sid} if sid else (), references)

        try:
            bundle = gas.review(
                args.project,
                sid,
                pseudonyms,
                selected_books,
                standalone=args.standalone or gas.STANDALONE,
                reason=getattr(args, "reason", None),
            )
        except gas.ReviewFailed:
            raise Rejected("GASの確認画面で処理を継続できませんでした．", "review_ui", "review") from None
        except gas_records.RecordRefused as exc:
            raise Rejected(str(exc), exc.reason, "prepare") from None
        if bundle is None:
            return {"ok": False, "declined": True, "status": "見送り"}
        if bundle == gas.REJECTED:  # Offered only for a spreadsheet's script (sid is set).
            store.reject_read(sid, "gas")
            raise Rejected("却下されました．管理画面で解除されるまで同じ取得は依頼できません．", "vetoed", "review")
        if bundle.spreadsheet_id != sid or (sid is None and bundle.label != args.standalone):
            raise Rejected("確認したGASと依頼の対象が一致しません．", "gas_release_mismatch", "review")
        if policy:
            before_publish.basis.update(book_rev=policy.book_rev)
        before_publish.basis.update(
            references={
                book: references.versions[book]
                for book in sorted(set(bundle.disclosed_books()) - {sid})
                if book in references.versions
            }
        )
        check()
        try:
            folder = gas.publish(args.project, bundle, pseudonyms, publisher=before_publish)
        except gas.PublicationRejected as exc:
            raise Rejected(
                "GASの共有前に停止しました．旧版と共有先を確認してください．", exc.reason, "publish"
            ) from None
        withheld = len(bundle.results) - len(bundle.shared)
        return {
            "ok": True,
            "release_handle": folder.name,
            "status": (
                f"GASソースを共有しました　{folder.absolute().relative_to(args.project.absolute()).as_posix()}/　{len(bundle.shared)} ファイル"
                + (f"（解析できず共有しなかったファイル {withheld} 件）" if withheld else "")
            ),
        }

    if args.verify:
        check()
        try:
            path, digest, doc = cell_exports.verify_shared(args.project, args.verify, sid, kind=kind, store=store)
            check()
            locator = f"shared/{path.name}"
            before_publish.ref = dict(project=args.project.name, scope=kind, locator=locator, sha256=digest)
        except OSError, ValueError, sqlite3.Error:
            raise Rejected(
                "共有したセルを共有記録と照合できません．再共有せず，管理者に照合を依頼してください．",
                "cells_release_mismatch",
                "revalidate",
            ) from None
        label = "指定行共有記録" if kind == "header" else "セル共有記録"
        return {
            "ok": True,
            "selected_count": len(doc["cells"]),
            "status": f"{label}と一致しました　{locator}　{len(doc['cells'])} セル",
        }

    mask_sheet_names = True

    header_name = args.save_as.name if kind == "header" and args.save_as else None
    if kind == "header" and mode == "許可" and not args.groups and not getattr(args, "mask_rules", ()):
        client = connect()
        ranges, grid_sheets = _sheet_ids(client, args)

        def included(gid, area, headers):
            return gid is not None and store.allows_header(headers, gid, area.first_row, area.first_col, area.last_col)

        check()
        headers = store.headers(sid)
        if all(included(gid, area, headers) for gid, area in ranges):
            observed_from = datetime.now(timezone.utc).isoformat(timespec="seconds")
            candidates = []
            seen = set()
            for gid, area in ranges:
                check()
                if not included(gid, area, store.headers(sid)):
                    raise Rejected("指定行の許可範囲が変更されました．", "policy_changed")
                for candidate in fetch_candidates(client, sid, area, expected_gid=gid, epoch=before_publish.attempt):
                    key = (candidate.sheet, candidate.cell)
                    if key not in seen and candidate.value_type != "blank":
                        seen.add(key)
                        candidates.append(candidate)
            observed_to = datetime.now(timezone.utc).isoformat(timespec="seconds")
            check()
            headers = store.headers(sid)
            if not all(included(gid, area, headers) for gid, area in ranges):
                raise Rejected("指定行の許可範囲が変更されました．", "policy_changed")
            sheet_ids_map = {title: gid for title, gid in grid_sheets}
            # Expiry does not bump the revision. Recheck real names at publication.
            real_header_names = allow_header_names()
            sheet_labels = None
            pseudonyms = None
            if not real_header_names:
                pseudonyms = cell_exports.project_pseudonyms(args.project)
                pseudonyms.remember(
                    sid,
                    {"sheets": [{"name": title, "sheet_id": gid} for title, gid in grid_sheets]},
                )
                # Persist the lookup now: later GAS shares and structure reads
                # resolve tab names through the saved index, not this process.
                cell_exports.save_index(args.project, pseudonyms)
                sheet_labels = {title: pseudonyms.sheet(sid, title) for title, _ in grid_sheets}
            payload = approved_payload(
                sid,
                candidates,
                sheet_ids=sheet_ids_map,
                observed_from=observed_from,
                observed_to=observed_to,
                masked_info={},
                sheet_labels=sheet_labels,
            )
            resolved_areas = tuple(area for _, area in ranges)
            return _publish_cells(
                args, payload, header_name, kind, before_publish, automatic=True, resolved_ranges=resolved_areas
            )

    check()

    def pseudonyms_factory():
        return cell_exports.project_pseudonyms(args.project)

    # Manual review (cells, and headers outside the registered auto range) defaults to
    # pseudonyms plus tab IDs and offers including the real tab names for this share
    # only; the private save also defaults to masked. The registered auto header
    # path above follows the structure auto approval.
    result = _review_cells(
        args,
        connect=connect,
        on_title=lambda t: store.set_book_title(sid, t),
        mask_sheet_names=mask_sheet_names,
        pseudonyms_factory=pseudonyms_factory,
        sheet_name_choice=True,
    )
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

    def show(message, **kwargs):
        # Displaying a settled verdict must not replace it when the display fails.
        try:
            report(message, **kwargs)
        except Exception as exc:
            access.record_error(exc, stage="execute", attempt_id=attempt)

    reason = stage = None
    try:
        if mode == "禁止" and not getattr(args, "verify", False):
            result = {"ok": False, "status": "禁止"}
            reason, stage = "forbidden", "admission"
        else:
            result = _perform(store, kind, args, mode, publication, policy)
        status = "取得" if result["ok"] else "索引を保存できなかった" if result.get("partial") else result["status"]
    except Exception as exc:
        explicitly_uncertain = isinstance(exc, gas.PublicationUncertain)
        uncertain = publication.exposure_started or explicitly_uncertain
        if uncertain or not isinstance(exc, Rejected):
            stage = "publish" if uncertain else "execute"
            access.record_error(exc, stage=stage, attempt_id=attempt)
        if publication.visible or uncertain:
            known = publication.visible and not explicitly_uncertain
            verdict = "published_unrecorded" if known else "publication_unknown"
            show(
                "ファイルは共有先に保存済みです．再送せず，共有先の内容と履歴を照合してください．"
                if known
                else "共有されたか確認できません．すでに共有先から読める可能性があります．再送せず，共有先と履歴を照合してください．",
                file=sys.stderr,
            )
            return outcome.Outcome(
                verdict,
                attempt_id=attempt,
                backend=kind,
                reason=outcome.reason_for(exc),
                stage="history" if known else "publish",
            )
        if isinstance(exc, Rejected):
            result, status = {"ok": False, "status": str(exc)}, "取得中止"
            reason, stage = exc.reason, exc.stage
        else:
            result, status = {"ok": False, "status": "取得できませんでした．接続と設定を確認してください．"}, "取得失敗"
            reason = outcome.reason_for(exc)
    is_verify = bool(getattr(args, "verify", False))
    verdict = "verified" if is_verify else "artifact_released"
    if not result["ok"]:
        verdict = (
            "published_unrecorded" if result.get("partial") else "declined" if result.get("declined") else "rejected"
        )
    if verdict != "rejected":
        reason = None
    if reason is not None:
        store.set_attempt_reason(attempt, reason, stage=stage)
        result["status"] += f"　理由: {outcome.REASONS[reason]}"
    state = {
        "published_unrecorded": "HISTORY_PENDING",
        "artifact_released": "PUBLISHED",
        "verified": "NOOP",
        "rejected": "ABORTED_PRE_SEND",
        "declined": "DECLINED",
    }[verdict]
    save_grant = result.get("save_grant")
    grant = "failed" if save_grant else "unchanged"
    try:
        verify_label = {
            "gas": "GAS共有記録の照合",
            "header": "指定行共有記録の照合",
            "cells": "セル共有記録の照合",
        }.get(kind, access.READS[kind])
        label = verify_label if is_verify else access.READS[kind]
        if publication.signed_in:
            label += "（自分のGoogleログインでの読み取りを承認）"
        store.log(book, status, label, attempt_id=attempt)
        publication.complete(state, outcome.RESULTS[verdict][1])
    except sqlite3.Error as exc:
        access.record_error(exc, stage="history", attempt_id=attempt)
        reason, stage = "history_db", "history"
        show("履歴を記録できませんでした．再依頼せず，保存結果を確認してください．", file=sys.stderr)
        verdict = "published_unrecorded" if verdict in ("artifact_released", "published_unrecorded") else "unknown"
    else:
        if save_grant:
            grant = save_grant()
            if grant != "saved":
                result["status"] += "　今後の許可は未保存です．再送しないでください．"
        show(result["status"], file=sys.stdout if result["ok"] else sys.stderr)
    success = verdict in ("verified", "artifact_released")
    counts = {k: result[k] for k in ("selected_count", "unselected_count", "proposed_count") if k in result}
    try:
        result_code = outcome.Outcome(
            verdict,
            grant_result=grant,
            attempt_id=attempt,
            backend=kind,
            public_artifact_ref=publication.ref if success else None,
            release_handle=result.get("release_handle") if success else None,
            skipped_cells=result.get("skipped_cells") if verdict in ("artifact_released", "declined") else None,
            denied_cells=result.get("denied_cells") if verdict in ("artifact_released", "declined") else None,
            reason=reason,
            stage=stage,
            **counts,
        )
    except ValueError:
        if not publication.visible or verdict != "artifact_released":
            raise
        # The confirmed receipt remains authoritative if the handoff cannot be encoded.
        result_code = outcome.Outcome(verdict, attempt_id=attempt, backend=kind, **counts)
        show("共有済みです．再送せず，履歴で共有記録を確認してください．", file=sys.stderr)
    return result_code


def run(kind, args):
    return access.run(lambda store: execute(store, kind, args))
