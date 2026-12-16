"""Public result vocabulary. Private display text never enters the wire projection."""
from contextvars import ContextVar
import json
import re
import secrets
import sys

from . import projects

SCHEMA = "spsheet.result/1"
SCHEMA_V2 = "spsheet.result/2"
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
    "retry_available": "同じ変更案が送信前に停止しています．人が spsheet-write retry で再確認できます",
    "already_submitted": "同じ変更案を受付済みです．以前の試行を管理画面で照合してください",
    "gas_release_missing": "有効なGAS共有世代がありません",
    "gas_release_acl": "GAS共有世代のアクセス制限を確認できません",
    "gas_receipt_missing": "GAS共有世代の共有記録がありません",
    "gas_history_unconfirmed": "GAS共有の履歴が未確定です",
    "gas_release_mismatch": "GAS共有世代の内容が共有記録と一致しません",
    "internal": "内部エラーです．実行者の errors.log に例外の種類と場所があります",
}
HTTP_REASONS = {400: "google_bad_request", 401: "google_auth", 403: "google_permission",
                404: "google_not_found", 429: "google_rate_limit"}


def http_reason(status):
    if type(status) is not int:
        return "google_other"
    return HTTP_REASONS.get(status, "google_server" if 500 <= status < 600 else "google_other")


def reason_for(exc):
    """Classify an exception by type and HTTP status only."""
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
                public_artifact_ref=None, reason=None):
        if reason is not None and reason not in REASONS:
            raise ValueError
        self = super().__new__(cls, message)
        self.reason = reason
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

    def project(self, command, ref, *, schema=SCHEMA):
        if not isinstance(ref, str) or not re.fullmatch("R-[0-9a-f]{32}", ref):
            raise ValueError
        if command not in ("read", "write") or self.status in (WRITE_ONLY if command == "read" else READ_ONLY):
            raise ValueError
        reconcile = self.code == 3 or self.status == "duplicate"
        action = "ask_human_reconcile" if reconcile else "none" if not self.code else "ask_human_review"
        if self.status == "unsupported":
            action = "update_receiver"
        if schema == SCHEMA and self.status in ("connection_unconfirmed", "not_sent"):
            raise ValueError
        if schema not in (SCHEMA, SCHEMA_V2):
            raise ValueError
        if schema == SCHEMA_V2 and self.public_artifact_ref is not None:
            action = "use_public_artifact_ref"
        result = dict(schema=schema, command=command, request_ref=ref, status=self.status,
                    phase="terminal", effect=self.effect, history="unverified" if reconcile else
                    "recorded" if self.effect != "none" else "not_asserted",
                    retryability="never_same_attempt", safe_next=action,
                    selected_count=self.selected_count, unselected_count=self.unselected_count,
                    grant_result=self.grant_result,
                    **({"release_handle": self.release_handle} if self.release_handle else {}))
        if schema == SCHEMA_V2 and self.public_artifact_ref is not None:
            result["public_artifact_ref"] = self.public_artifact_ref
        if schema == SCHEMA_V2 and self.reason is not None:
            result["reason"] = self.reason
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
            except (Exception, KeyboardInterrupt):
                result = Outcome("unknown")
        if result.status == "invalid":
            lines = [line.strip() for line in err.getvalue().splitlines() if line.strip()]
            if lines:
                print(lines[-1], file=sys.stderr, flush=True)
        schema = SCHEMA_V2 if (result.public_artifact_ref is not None or result.reason is not None
                               or result.status in ("connection_unconfirmed", "not_sent")) else SCHEMA
        print(json.dumps(result.project(command, ref, schema=schema), separators=(",", ":")))
        return result.code
    finally:
        current.reset(previous)
        request_ref.reset(token)
