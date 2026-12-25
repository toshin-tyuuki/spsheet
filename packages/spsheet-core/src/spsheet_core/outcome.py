"""Public result vocabulary. Private display text never enters the wire projection."""

import json
import re
import secrets
import sqlite3
import sys
from contextvars import ContextVar

from . import feedback as notes
from . import projects

SCHEMA = "spsheet.result/7"
HEADER_NAME = re.compile(r"header-\d{8}-\d{6}-\d{6}-[0-9a-f]{10}\.json")
request_ref = ContextVar("request_ref", default=None)
# (project, file name in its changes/) of the proposal being sent, recorded with
# the attempt so the dashboard opens that file instead of scanning every project.
proposal_file = ContextVar("proposal_file", default=None)
# Exit code, effect. Unknown status is a protocol error, never a success.
RESULTS = {
    "proposal_saved": (0, "none"),
    "applied": (0, "applied"),
    "applied_subset": (0, "applied"),
    "no_change": (0, "none"),
    "gas_candidate_exported": (0, "exported"),
    "artifact_released": (0, "published"),
    "verified": (0, "none"),
    "duplicate": (1, "none"),
    "declined": (1, "none"),
    "rejected": (1, "none"),
    "mixed": (1, "none"),
    "unsupported": (1, "none"),
    "invalid": (2, "none"),
    "unknown": (3, "unknown"),
    "applied_unrecorded": (3, "applied"),
    "exported_unrecorded": (3, "exported"),
    "published_unrecorded": (3, "published"),
    "publication_unknown": (3, "possibly_visible"),
    "busy": (4, "none"),
    "connection_unconfirmed": (1, "none"),
    "not_sent": (1, "none"),
}


# Why a request stopped. Fixed codes only: exception messages can contain cell values or names.
REASONS = {
    "vetoed": "却下された操作または取得が含まれています",
    "forbidden": "許可設定で禁止されています",
    "google_bad_request": "Google APIが要求を受け付けませんでした（HTTP 400）",
    "google_auth": "Googleの認証に失敗しました（HTTP 401など）．自分のGoogleログインでの読み取りを承認した場合は，人が棚卸しの token.json を削除し，フォルダの棚卸しを実行して同意し直してください",
    "google_permission": "対象への権限がありません（HTTP 403）",
    "google_not_found": "対象が見つかりません（HTTP 404）",
    "google_rate_limit": "Google APIの利用上限に達しました（HTTP 429）",
    "google_server": "Google側でエラーが起きました（HTTP 5xx）",
    "google_other": "Google APIが想定外の応答を返しました",
    "connection": "Googleとの通信に失敗しました",
    "review_ui": "確認画面を開けませんでした",
    "history_db": "履歴DBを読み書きできませんでした",
    "history_version": "履歴DBの形式が，このspsheetの版と合いません．人が spsheet-auto check で確認してください",
    "history_access": "履歴DBの保存先を開けないか，書き込めません．AIのサンドボックスがホームの .spsheet-auto への書き込みを止めていないか，人が確認してください",
    "request_invalid": "依頼または変更案の形式・指定値が不正です．案を修正してください",
    "write_arguments_invalid": "送信前の変更案と引数を確認してください",
    "read_arguments_invalid": "送信前の読み取り依頼の引数を確認してください",
    "target_changed": "対象のタブ・範囲が見つからないか，現在の構造と一致しません．構造を再取得して変更案を確認してください",
    "manual_review_required": "計算結果などに変更がどう影響するかを判定できません．人がシート上で影響を確認してください",
    "policy_changed": "確認中に許可・AIに渡す範囲の設定が変更されたか，期限が切れました．許可を確認してください",
    "gas_patch_mismatch": "GASの対象ファイルまたは変更前の文字列が共有版と一致しません．最新の共有版を使って変更案を作り直してください",
    "retry_available": "前回はこの変更案を適用せず，候補も出力していません．必要なら人が spsheet-write retry で再確認できます",
    "already_submitted": "同じ変更案は受付済みです．管理画面で前回の依頼と照合してください",
    "unresolved_write": "同じスプレッドシートに，結果が分からない変更が残っています．管理画面で前回の依頼と照合してください",
    "gas_release_missing": "共有したGASがありません",
    "gas_release_acl": "共有したGASのアクセス制限を確認できません",
    "gas_receipt_missing": "共有したGASの共有記録がありません",
    "gas_history_unconfirmed": "GASの共有履歴が確定していません",
    "cells_release_mismatch": "共有したセルの共有記録を確認できません．管理者に照合を依頼してください",
    "gas_release_mismatch": "共有したGASが共有記録と一致しません",
    "internal": "内部エラーが発生しました．実行側の担当者が errors.log に記録があるか確認してください",
    "protection": "実行前の保護状態を確認できません",
    "interrupted": "処理が中断されました．再実行せず履歴と反映先を確認してください",
    "local_io": "ローカルの読み書きに失敗しました．保存先と権限を確認してください",
    "selection_changed": "選択した操作が元の変更案と一致しません．変更案を確認してください",
    "observation_changed": "確認時と再取得時で対象の状態が変わりました．変更案を再確認してください",
    "payload_mismatch": "承認した送信内容と再作成した内容が一致しません．変更案を再確認してください",
    "approval_mismatch": "表示内容，注意事項，参照先の条件を承認時の内容と照合できません．変更案を再確認してください",
    "gas_plan_stale": "変更案の作成後にGASが再共有されました．共有した版を確認し，変更案を作り直してください",
    "gas_source_changed": "共有時から原本が変更されたか，照合できません",
    "gas_source_mismatch": "GASの配置フォルダが，登録したものと異なります．人が配置フォルダを開き，同じスプレッドシートのフォルダが複数あれば使わない方を配置領域の外へ移してください．移動・改名しただけなら，GASを再共有すると登録が更新されます．登録と履歴は変更していません",
    "gas_redaction_changed": "共有時の伏せ方を再現できません．原本が変わったか，構造を再取得して仮名が変わった場合や，共有記録・参照先の設定が共有時と一致しない場合があります．最新の共有を確認し，変更案を作り直してください",
    "gas_candidate_acl": "非公開候補のアクセス制限を確認できません",
    "gas_publish_volume": "作業領域と共有先のボリュームが異なります",
}
STAGES = {
    "admission": "受付",
    "history": "履歴の準備",
    "execute": "処理",
    "prepare": "対象の取得・準備",
    "review": "確認画面",
    "revalidate": "適用直前の再照合",
    "dispatch": "Googleへの変更送信",
    "publish": "ファイルの配置・共有",
    "reconcile": "結果と履歴の照合",
}
HTTP_REASONS = {
    400: "google_bad_request",
    401: "google_auth",
    403: "google_permission",
    404: "google_not_found",
    429: "google_rate_limit",
}


def http_reason(status):
    if type(status) is not int:
        return "google_other"
    return HTTP_REASONS.get(status, "google_server" if 500 <= status < 600 else "google_other")


def reason_for(exc):
    """Classify an exception by type and HTTP status only."""
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if type(status) is int:
        return http_reason(status)
    names = {cls.__module__.partition(".")[0] + "." + cls.__name__ for cls in type(exc).__mro__}
    if "spsheet_core.UnsupportedHistory" in names:
        return "history_version"
    if "sqlite3.Error" in names:
        # The low byte is the primary code. An exception raised by our own code has none.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        blocked = code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM)
        return "history_access" if blocked else "history_db"
    if "_tkinter.TclError" in names:
        return "review_ui"
    if (
        isinstance(exc, (ConnectionError, TimeoutError))
        or {"requests.RequestException", "urllib3.HTTPError", "google.TransportError"} & names
    ):
        return "connection"
    if "google.GoogleAuthError" in names:
        return "google_auth"
    if isinstance(exc, OSError):
        return "local_io"
    return "internal"


READ_ONLY = {"verified", "artifact_released", "published_unrecorded", "publication_unknown"}
WRITE_ONLY = {
    "proposal_saved",
    "applied",
    "applied_subset",
    "no_change",
    "gas_candidate_exported",
    "applied_unrecorded",
    "exported_unrecorded",
    "duplicate",
    "mixed",
}


def validate_public_artifact_ref(public_artifact_ref):
    if type(public_artifact_ref) is not dict or set(public_artifact_ref) != {"project", "scope", "locator", "sha256"}:
        raise ValueError
    project, scope, locator, sha256 = (public_artifact_ref[key] for key in ("project", "scope", "locator", "sha256"))
    parts = locator.split("/") if isinstance(locator, str) else ()
    if scope == "structure":
        path_ok = (
            len(parts) == 2
            and parts[0] == "data"
            and re.fullmatch(r"structure-\d{8}-\d{6}-\d{6}\.json", parts[1]) is not None
        )
    elif scope == "header":
        path_ok = len(parts) == 2 and parts[0] == "shared" and HEADER_NAME.fullmatch(parts[1]) is not None
    elif scope == "cells":
        path_ok = len(parts) == 2 and parts[0] == "shared" and parts[1].endswith(".json")
    elif scope == "gas":
        path_ok = (
            len(parts) == 4
            and parts[0] == "sources"
            and parts[2] == "releases"
            and re.fullmatch(r"rel-[0-9a-f]{32}", parts[3]) is not None
        )
    else:
        path_ok = False
    try:
        projects.project_name(project)
        if path_ok:
            for part in parts:
                projects.component(part)
    except ValueError, TypeError:
        path_ok = False
    if not path_ok or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise ValueError


class Outcome:
    def __init__(
        self,
        status,
        message="",
        *,
        selected_count=0,
        unselected_count=0,
        grant_result="unchanged",
        attempt_id=None,
        backend=None,
        release_handle=None,
        public_artifact_ref=None,
        reason=None,
        stage=None,
        proposed_count=None,
        denied_cells=None,
        applied_ops=None,
        hint=None,
        skipped_cells=None,
        denied_ops=None,
        feedback=None,
    ):
        if reason is not None and reason not in REASONS:
            raise ValueError
        if stage is not None and stage not in STAGES:
            raise ValueError
        if proposed_count is not None and (type(proposed_count) is not int or proposed_count < 0):
            raise ValueError
        self.message = message
        if feedback is not None:
            notes.validate(feedback)
        self.feedback = feedback
        if denied_ops is not None and (
            not isinstance(denied_ops, list)
            or not denied_ops
            or proposed_count is None
            or any(type(i) is not int or not 1 <= i <= proposed_count for i in denied_ops)
            or denied_ops != sorted(set(denied_ops))
        ):
            raise ValueError
        # mixed: some operations were rejected and the rest were closed unsent.
        if status == "mixed" and not (denied_ops and len(denied_ops) < proposed_count):
            raise ValueError
        self.denied_ops = denied_ops
        self.skipped_cells = skipped_cells
        if any(
            items is not None and (not isinstance(items, list) or not items) for items in (denied_cells, skipped_cells)
        ):
            raise ValueError
        positions = (denied_cells or []) + (skipped_cells or [])
        if positions:
            if (
                status not in ("artifact_released", "declined")
                or not 1 <= len(positions) <= min(2400, unselected_count)
                or any(
                    not isinstance(pair, list)
                    or len(pair) != 2
                    or type(pair[0]) is not int
                    or not 1 <= pair[0] <= 12
                    or not isinstance(pair[1], str)
                    or not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,9}", pair[1])
                    for pair in positions
                )
                or len(set(map(tuple, positions))) != len(positions)
            ):
                raise ValueError
        if status == "applied_subset":
            if (
                not isinstance(applied_ops, list)
                or not selected_count
                or not unselected_count
                or len(applied_ops) != selected_count
                or proposed_count != selected_count + unselected_count
                or any(type(i) is not int or not 1 <= i <= proposed_count for i in applied_ops)
                or applied_ops != sorted(set(applied_ops))
            ):
                raise ValueError
        elif applied_ops is not None:
            raise ValueError
        self.applied_ops, self.hint = applied_ops, hint
        self.denied_cells = denied_cells
        self.reason, self.stage, self.proposed_count = reason, stage, proposed_count
        self.code, self.effect = RESULTS[status]
        if grant_result not in ("unchanged", "saved", "conflict", "failed"):
            raise ValueError
        if any(type(n) is not int or n < 0 for n in (selected_count, unselected_count)):
            raise ValueError
        self.status, self.grant_result = status, grant_result
        self.selected_count, self.unselected_count = selected_count, unselected_count
        if release_handle is not None and (
            status not in ("verified", "artifact_released")
            or not isinstance(release_handle, str)
            or not re.fullmatch("rel-[0-9a-f]{32}", release_handle)
        ):
            raise ValueError
        self.release_handle = release_handle
        if public_artifact_ref is not None:
            if status not in ("artifact_released", "verified"):
                raise ValueError
            validate_public_artifact_ref(public_artifact_ref)
        self.public_artifact_ref = public_artifact_ref
        self.attempt_id, self.backend = attempt_id, backend

    def project(self, command, ref):
        if not isinstance(ref, str) or not re.fullmatch("R-[0-9a-f]{32}", ref):
            raise ValueError
        if command not in ("read", "write") or self.status in (WRITE_ONLY if command == "read" else READ_ONLY):
            raise ValueError
        retry_review = (
            self.status == "duplicate"
            and self.reason == "retry_available"
            and self.stage == "admission"
            and self.proposed_count
            and not self.selected_count
        )
        # Refused at admission: no attempt was recorded, so there is no history to reconcile.
        reconcile = not (self.status == "invalid" and self.stage == "admission") and (
            self.code == 3
            or (self.status == "duplicate" and not retry_review and self.reason != "vetoed")
            or self.stage == "reconcile"
            or self.reason
            in {
                "already_submitted",
                "unresolved_write",
                "gas_receipt_missing",
                "gas_history_unconfirmed",
                "gas_release_mismatch",
                "cells_release_mismatch",
            }
        )
        action = "ask_human_reconcile" if reconcile else "none" if not self.code else "ask_human_review"
        if (
            self.status == "invalid"
            and self.attempt_id is None
            and self.stage == "prepare"
            and self.reason == f"{command}_arguments_invalid"
        ):
            action = "correct_arguments"
        if self.status == "unsupported":
            action = "update_receiver"
        if self.public_artifact_ref is not None:
            action = "use_public_artifact_ref"
        result = dict(
            schema=SCHEMA,
            command=command,
            request_ref=ref,
            status=self.status,
            phase="terminal",
            effect=self.effect,
            history="unverified" if reconcile else "recorded" if self.effect != "none" else "not_asserted",
            retryability="never_same_attempt",
            safe_next=action,
            selected_count=self.selected_count,
            unselected_count=self.unselected_count,
            grant_result=self.grant_result,
        )
        for key in ("release_handle", "public_artifact_ref", "reason", "stage", "proposed_count"):
            if getattr(self, key) is not None:
                result[key] = getattr(self, key)
        if self.hint and action == "correct_arguments":
            result["hint"] = self.hint
        if self.applied_ops is not None:
            result["applied_ops"] = self.applied_ops
        if self.feedback:
            result["feedback"] = self.feedback
        if self.denied_ops:
            if command != "write" or set(self.denied_ops).intersection(self.applied_ops or []):
                raise ValueError
            result["denied_ops"] = self.denied_ops
        if self.skipped_cells:
            if command != "read":
                raise ValueError
            result["skipped_cells"] = self.skipped_cells
        if self.denied_cells is not None:
            if command != "read":
                raise ValueError
            result["denied_cells"] = self.denied_cells
        if self.proposed_count is not None and command == "write":
            # The DB uses (0, N) for a proposal without approval.
            # This is not a decision to exclude N operations.
            if self.selected_count == 0:
                result["unselected_count"] = 0
            elif self.selected_count + self.unselected_count != self.proposed_count:
                raise ValueError
        return result


def _from_exit_code(code):
    """The result for a stop that never settled one (exit code only).

    Used solely where processing stopped before returning an Outcome, such
    as an argument parser's SystemExit. Settled processing returns its
    Outcome directly; only CLI exits convert it to an integer code.
    """
    return Outcome({1: "rejected", 2: "invalid", 4: "busy"}.get(code, "unknown"))


def attach_feedback(result):
    """Attach validated supplementary notes to a settled result.

    The operation has already finished, so malformed notes are recorded
    and ignored instead of replacing or undoing the settled result.
    """
    try:
        items = notes.messages.get()
        if items:
            notes.validate(items)
            result.feedback = items
    except Exception as exc:
        from . import access

        access.record_error(exc, stage="execute")
    return result


def json_requested(argv):
    options = argv[: argv.index("--")] if "--" in argv else argv
    return not {"-h", "--help"}.intersection(options) and any(
        option == "--result-format=json"
        or (option == "--result-format" and i + 1 < len(options) and options[i + 1] == "json")
        for i, option in enumerate(options)
    )


def run_json(command, invoke):
    """Run one JSON-mode command and return its exit code (the CLI exit).

    ``invoke`` settles and returns its Outcome directly. A reporting failure
    after settlement happens inside the invoke path, which guards its own
    report, so an exception reaching here never settled a result: it becomes
    "unknown" (or the exit-code result for a parser's SystemExit).
    """
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    ref = "R-" + secrets.token_hex(16)
    with request_ref.set(ref), notes.messages.set(None):
        print(ref, file=sys.stderr, flush=True)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            try:
                result = invoke()
                if type(result) is int:  # A plain exit path settled no Outcome.
                    result = _from_exit_code(result)
            except SystemExit as exc:
                result = _from_exit_code(exc.code)
            except (Exception, KeyboardInterrupt) as exc:
                from . import access

                access.record_error(exc, stage="execute")
                result = Outcome("unknown", reason=reason_for(exc), stage="execute")
        attach_feedback(result)
        projected = result.project(command, ref)
        if result.status == "invalid":
            # Never echo argparse stderr: it may include paths, proposal text or values.
            hint = projected.get("hint")
            print(hint or REASONS.get(result.reason, "引数と提案形式を確認してください．"), file=sys.stderr, flush=True)
        print(json.dumps(projected, separators=(",", ":")))
        return result.code
