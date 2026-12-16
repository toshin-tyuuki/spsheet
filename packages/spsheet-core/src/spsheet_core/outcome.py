"""Public result vocabulary. Private display text never enters the wire projection."""
from contextvars import ContextVar
import json
import re
import secrets
import sys

from . import projects

SCHEMA = "spsheet.result/1"
SCHEMA_V2 = "spsheet.result/2"
SCHEMA_V3 = "spsheet.result/3"
HEADER_NAME = re.compile(r"header-\d{8}-\d{6}-\d{6}-[0-9a-f]{10}\.json")
request_ref = ContextVar("request_ref", default=None)
current = ContextVar("current", default=None)
# Exit code, effect. Unknown status is a protocol error, never a success.
RESULTS = {
    "proposal_saved": (0, "none"), "applied": (0, "applied"),
    "applied_subset": (0, "applied"), "no_change": (0, "none"),
    "gas_candidate_exported": (0, "exported"), "artifact_released": (0, "published"),
    "verified": (0, "none"), "duplicate": (1, "none"), "declined": (1, "none"),
    "rejected": (1, "none"), "unsupported": (1, "none"), "invalid": (2, "none"),
    "unknown": (3, "unknown"), "applied_unrecorded": (3, "applied"),
    "exported_unrecorded": (3, "exported"), "published_unrecorded": (3, "published"),
    "publication_unknown": (3, "possibly_visible"), "busy": (4, "none"),
    "connection_unconfirmed": (1, "none"), "not_sent": (1, "none"),
}


# Why a request stopped. Fixed codes only: exception messages can contain cell values or names.
REASONS = {
    "forbidden": "許可設定で禁止されています",
    "google_bad_request": "Google APIが要求を受け付けませんでした（HTTP 400）",
    "google_auth": "Googleの認証に失敗しました（HTTP 401）",
    "google_permission": "対象への権限がありません（HTTP 403）",
    "google_not_found": "対象が見つかりません（HTTP 404）",
    "google_rate_limit": "Google APIの利用上限に達しました（HTTP 429）",
    "google_server": "Google側でエラーが起きました（HTTP 5xx）",
    "google_other": "Google APIが想定外の応答を返しました",
    "connection": "Googleとの通信に失敗しました",
    "review_ui": "確認画面を開けませんでした",
    "history_db": "履歴DBを読み書きできませんでした",
    "precheck": "送信前の照合で対象・許可・内容の不一致を検出しました",
    "retry_available": "同じ案に適用・候補出力のない履歴があります．必要なら人が spsheet-write retry で新たに確認できます",
    "already_submitted": "同じ変更案を受付済みです．以前の試行を管理画面で照合してください",
    "gas_release_missing": "有効なGAS共有世代がありません",
    "gas_release_acl": "GAS共有世代のアクセス制限を確認できません",
    "gas_receipt_missing": "GAS共有世代の共有記録がありません",
    "gas_history_unconfirmed": "GAS共有の履歴が未確定です",
    "gas_release_mismatch": "GAS共有世代の内容が共有記録と一致しません",
    "internal": "内部エラーです．実行者が errors.log に記録があるか確認してください",
}
# Old receivers validate by projecting the entire result, including the reason vocabulary.
REASONS_V2 = frozenset(REASONS)
REASONS.update({
    "protection": "実行前の保護状態を確認できません",
    "interrupted": "処理が中断されました．再実行せず履歴と反映先を確認してください",
    "local_io": "ローカルの読み書きに失敗しました．保存先と権限を確認してください",
    "selection_changed": "選択と元の提案が一致しません．提案を確認してください",
    "observation_changed": "確認時と再取得時で対象の状態が変わりました．再レビューが必要です",
    "payload_mismatch": "承認した送信内容と再作成した内容が一致しません．再レビューが必要です",
    "approval_mismatch": "承認した表示・注意事項・参照前提の照合に失敗しました．再レビューが必要です",
    "gas_plan_stale": "計画作成後に再共有されています．世代を照合し，案を作り直してください",
    "gas_source_changed": "共有時から原本が変更されたか，照合できません",
    "gas_redaction_changed": "共有時の伏せ方を再現できません．開示上限を変更した場合や構造を再取得した場合は最新の共有を確認してください",
    "gas_candidate_acl": "非公開候補のアクセス制限を確認できません",
    "gas_publish_volume": "作業領域と公開先のボリュームが異なります",
})
STAGES = {
    "admission": "受付", "history": "履歴の準備", "execute": "実行",
    "prepare": "対象の取得・準備", "review": "確認画面", "revalidate": "適用直前の再照合",
    "dispatch": "Googleへの変更送信", "publish": "ファイルの配置・公開", "reconcile": "結果と履歴の照合",
}
HTTP_REASONS = {400: "google_bad_request", 401: "google_auth", 403: "google_permission",
                404: "google_not_found", 429: "google_rate_limit"}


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
    if "sqlite3.Error" in names:
        return "history_db"
    if "_tkinter.TclError" in names:
        return "review_ui"
    if isinstance(exc, (ConnectionError, TimeoutError)) or {"requests.RequestException",
                                                            "urllib3.HTTPError"} & names:
        return "connection"
    if isinstance(exc, OSError):
        return "local_io"
    return "internal"


READ_ONLY = {"verified", "artifact_released", "published_unrecorded", "publication_unknown"}
WRITE_ONLY = {"proposal_saved", "applied", "applied_subset", "no_change", "gas_candidate_exported",
              "applied_unrecorded", "exported_unrecorded", "duplicate"}


def validate_public_artifact_ref(public_artifact_ref):
    if (type(public_artifact_ref) is not dict
            or set(public_artifact_ref) != {"project", "scope", "locator", "sha256"}):
        raise ValueError
    project, scope, locator, sha256 = (public_artifact_ref[key] for key in
                                       ("project", "scope", "locator", "sha256"))
    parts = locator.split("/") if isinstance(locator, str) else ()
    if scope == "structure":
        path_ok = (len(parts) == 2 and parts[0] == "data"
                   and re.fullmatch(r"structure-\d{8}-\d{6}-\d{6}\.json", parts[1]) is not None)
    elif scope == "header":
        path_ok = (len(parts) == 2 and parts[0] == "shared"
                   and HEADER_NAME.fullmatch(parts[1]) is not None)
    elif scope == "cells":
        path_ok = len(parts) == 2 and parts[0] == "shared" and parts[1].endswith(".json")
    elif scope == "gas":
        path_ok = (len(parts) == 4 and parts[0] == "sources" and parts[2] == "releases"
                   and re.fullmatch(r"rel-[0-9a-f]{32}", parts[3]) is not None)
    else:
        path_ok = False
    try:
        projects.project_name(project)
        if path_ok:
            for part in parts:
                projects.component(part)
    except (ValueError, TypeError):
        path_ok = False
    if (not path_ok or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256)):
        raise ValueError


class Outcome(str):
    """Keep v1 display compatibility while carrying an independent verdict."""
    def __new__(cls, status, message="", *, selected_count=0, unselected_count=0,
                grant_result="unchanged", attempt_id=None, backend=None, release_handle=None,
                public_artifact_ref=None, reason=None, stage=None, proposed_count=None):
        if reason is not None and reason not in REASONS:
            raise ValueError
        if stage is not None and stage not in STAGES:
            raise ValueError
        if proposed_count is not None and (type(proposed_count) is not int or proposed_count < 0):
            raise ValueError
        self = super().__new__(cls, message)
        self.reason, self.stage, self.proposed_count = reason, stage, proposed_count
        self.code, self.effect = RESULTS[status]
        if grant_result not in ("unchanged", "saved", "conflict", "failed"):
            raise ValueError
        if any(type(n) is not int or n < 0 for n in (selected_count, unselected_count)):
            raise ValueError
        self.status, self.grant_result = status, grant_result
        self.selected_count, self.unselected_count = selected_count, unselected_count
        if release_handle is not None and (status not in ("verified", "artifact_released")
                or not isinstance(release_handle, str) or not re.fullmatch("rel-[0-9a-f]{32}", release_handle)):
            raise ValueError
        self.release_handle = release_handle
        if public_artifact_ref is not None:
            if status not in ("artifact_released", "verified"):
                raise ValueError
            validate_public_artifact_ref(public_artifact_ref)
        self.public_artifact_ref = public_artifact_ref
        self.attempt_id, self.backend = attempt_id, backend
        return self

    def preferred_schema(self):
        # A v2 peer's retry_available never attests the stricter v3 eligibility checks.
        if (self.stage is not None or self.proposed_count is not None
                or (self.reason is not None and self.reason not in REASONS_V2)):
            return SCHEMA_V3
        if (self.public_artifact_ref is not None or self.reason is not None
                or self.status in ("connection_unconfirmed", "not_sent")):
            return SCHEMA_V2
        return SCHEMA

    def project(self, command, ref, *, schema=SCHEMA):
        if not isinstance(ref, str) or not re.fullmatch("R-[0-9a-f]{32}", ref):
            raise ValueError
        if command not in ("read", "write") or self.status in (WRITE_ONLY if command == "read" else READ_ONLY):
            raise ValueError
        modern = schema == SCHEMA_V3
        retry_review = (modern and self.status == "duplicate" and self.reason == "retry_available"
                        and self.stage == "admission" and self.proposed_count and not self.selected_count)
        reconcile = (self.code == 3 or (self.status == "duplicate" and not retry_review)
                     or (modern and (self.stage == "reconcile" or self.reason in {
                         "gas_receipt_missing", "gas_history_unconfirmed", "gas_release_mismatch"})))
        action = "ask_human_reconcile" if reconcile else "none" if not self.code else "ask_human_review"
        if self.status == "unsupported":
            action = "update_receiver"
        if schema == SCHEMA and self.status in ("connection_unconfirmed", "not_sent"):
            raise ValueError
        if schema not in (SCHEMA, SCHEMA_V2, SCHEMA_V3):
            raise ValueError
        if schema != SCHEMA and self.public_artifact_ref is not None:
            action = "use_public_artifact_ref"
        result = dict(schema=schema, command=command, request_ref=ref, status=self.status,
                    phase="terminal", effect=self.effect, history="unverified" if reconcile else
                    "recorded" if self.effect != "none" else "not_asserted",
                    retryability="never_same_attempt", safe_next=action,
                    selected_count=self.selected_count, unselected_count=self.unselected_count,
                    grant_result=self.grant_result,
                    **({"release_handle": self.release_handle} if self.release_handle else {}))
        if schema != SCHEMA and self.public_artifact_ref is not None:
            result["public_artifact_ref"] = self.public_artifact_ref
        if self.reason is not None and (modern or (schema == SCHEMA_V2 and self.reason in REASONS_V2)):
            result["reason"] = self.reason
        if modern and self.stage is not None:
            result["stage"] = self.stage
        if modern and self.proposed_count is not None:
            result["proposed_count"] = self.proposed_count
            if command == "write":
                # The v5 DB and old wire format use (0, N) for a proposal without
                # approval. This is not a decision to exclude N operations.
                if self.selected_count == 0:
                    result["unselected_count"] = 0
                elif self.selected_count + self.unselected_count != self.proposed_count:
                    raise ValueError
        return result


def finish(result):
    current.set(result)
    return result.code


def resolved(code):
    result = current.get()
    if result is not None and result.code == code:
        return result
    return Outcome({1: "rejected", 2: "invalid", 4: "busy"}.get(code, "unknown"))


def json_requested(argv):
    options = argv[:argv.index("--")] if "--" in argv else argv
    return not {"-h", "--help"}.intersection(options) and any(
        option in ("--result-format", "--result-format=json") for option in options)


def run_json(command, invoke):
    from contextlib import redirect_stdout, redirect_stderr
    from io import StringIO
    ref = "R-" + secrets.token_hex(16)
    token = request_ref.set(ref)
    previous = current.set(None)
    err = StringIO()
    try:
        print(ref, file=sys.stderr, flush=True)
        with redirect_stdout(StringIO()), redirect_stderr(err):
            try:
                result = resolved(invoke())
            except SystemExit as exc:
                result = resolved(exc.code)
            except (Exception, KeyboardInterrupt) as exc:
                from . import access
                access.record_error(exc)
                # A reporting failure after finish() cannot undo an observed effect.
                result = current.get()
                if result is None:
                    result = Outcome("unknown", reason=reason_for(exc), stage="execute")
        if result.status == "invalid":
            # argparse diagnostics can contain paths or proposal text. Select a
            # fixed hint, never echo captured stderr onto the public channel.
            error = err.getvalue().rstrip().rpartition("\n")[2]
            if error:
                hint = next((text for token, text in (
                    ("依頼の種類", "依頼の種類は structure，header，cells，gas のいずれかです．"),
                    ("-o/--output", "提案の保存先を -o/--output で指定してください．"),
                    ("保存先", "保存先とその権限を確認してください．"),
                    ("--project", "--project の案件名を確認してください．"),
                ) if token in error), "引数と提案形式を確認してください．")
                print(hint, file=sys.stderr, flush=True)
        schema = result.preferred_schema()
        print(json.dumps(result.project(command, ref, schema=schema), separators=(",", ":")))
        return result.code
    finally:
        current.reset(previous)
        request_ref.reset(token)
