"""Single-request loopback receiver started by a human in a trusted checkout."""
from contextlib import contextmanager
import hmac
import json
import secrets
import socket
import sqlite3
import sys

from spsheet_core import access, outcome, projects, protection, receiver
from spsheet_get import execution
from spsheet_write import cli, changes


class _InvalidRequest(ValueError):
    """Validation error before any store, network, or filesystem side effect."""


def dispatch(request):
    # Return only explicit command results. Never forward process output or tracebacks.
    if type(request) is dict and set(request) == {"health"} and request["health"] is True:
        return 0, "受信側は応答しています．"
    if type(request) is dict and set(request) == {"capabilities"} and request["capabilities"] is True:
        return 0, outcome.SCHEMA
    if (type(request) is dict and set(request) == {"capabilities", "schema"}
            and request["capabilities"] is True and request["schema"] in (outcome.SCHEMA_V2, outcome.SCHEMA_V3)):
        return 0, request["schema"]
    if type(request) is dict and set(request) == {"schema", "request_ref", "payload"}:
        ref, payload = request["request_ref"], request["payload"]
        schema = request["schema"]
        if schema not in (outcome.SCHEMA, outcome.SCHEMA_V2, outcome.SCHEMA_V3) or type(payload) is not dict or set(payload) not in (
                {"read", "args"}, {"write", "review", "project"}):
            raise ValueError
        command = "read" if "read" in payload else "write"
        outcome.Outcome("invalid").project(command, ref)  # Validate before executing.
        token = outcome.request_ref.set(ref)
        previous = outcome.current.set(None)
        try:
            code, _ = dispatch(payload)
            result = outcome.resolved(code)
        except _InvalidRequest:
            result = outcome.Outcome("invalid")
        except Exception as exc:
            # The unwrapped dispatch owns the pre-execution validation. After
            # that point an unexpected failure cannot prove no side effect.
            access.record_error(exc, stage="execute")
            result = outcome.Outcome("unknown", reason=outcome.reason_for(exc), stage="execute")
        finally:
            outcome.current.reset(previous)
            outcome.request_ref.reset(token)
        return result.code, receiver.encode(result.project(command, ref, schema=schema)).decode()
    messages = []

    def report(message, **kwargs):
        messages.append(message)

    if isinstance(request, dict) and set(request) == {"read", "args"}:
        kind = request["read"]
        try:
            _, args = execution.read_request(kind, request["args"])
        except (ValueError, TypeError, RecursionError, KeyError, OSError) as exc:
            raise _InvalidRequest from exc
        code = access.run(lambda store: execution.execute(store, kind, args, report=report), report=report)
    elif isinstance(request, dict) and set(request) == {"write", "review", "project", "retry"}:
        # The sender's session key is readable by the AI, so a forwarded flag cannot prove that a
        # human asked. Re-examining a declined proposal is a human action on this side, like manage.
        return 1, cli.RETRY_ON_RECEIVER
    elif isinstance(request, dict) and set(request) == {"write", "review", "project"}:
        try:
            project = request["project"]
            if project is not None:
                projects.project_name(project)
            if type(request["review"]) is not bool:
                raise ValueError
            proposal = changes.plan_from_obj(request["write"])
        except (ValueError, TypeError, RecursionError, KeyError, OSError) as exc:
            raise _InvalidRequest from exc
        code = cli.execute_local(proposal, require_review=request["review"],
                                 project=project, report=report)
    else:
        raise ValueError
    return code, "\n".join(messages)


def handle(sock, key):
    sock.settimeout(5)
    with sock.makefile("rb") as stream:
        challenge = stream.read(32)
        if len(challenge) != 32:
            return
        nonce = secrets.token_bytes(32)
        sock.sendall(nonce + receiver.mac(key, b"server" + challenge + nonce))
        signature = stream.read(32)
        raw = receiver.receive(stream)
        if not hmac.compare_digest(signature, receiver.mac(key, b"request" + nonce + raw)):
            return
        try:
            request = json.loads(raw.decode(), object_pairs_hook=changes.unique)
            probe_req = type(request) is dict and ("health" in request or "capabilities" in request)
            if not probe_req:
                print("依頼を処理しています．終了までお待ちください．", flush=True)
            result = dispatch(request)
            if not probe_req:
                print(f"処理終了（終了コード {result[0]}）", flush=True)
        except (ValueError, TypeError, RecursionError, KeyError, OSError):
            print("依頼を受け付けられませんでした．", file=sys.stderr)
            result = (1, "依頼の形式，案件名，保存先を確認してください．")
        response = receiver.encode(result)
        sock.sendall(receiver.mac(key, b"result" + nonce + response) + response + b"\n")


@contextmanager
def listen():
    directory = projects.direct(receiver.FOLDER)
    directory.mkdir(mode=0o700, exist_ok=True)
    with access.exclusive(directory), socket.socket() as listener:
        listener.bind((receiver.HOST, 0))
        listener.listen(1)
        listener.settimeout(0.5)
        key = secrets.token_bytes(32)
        session = receiver.SESSION
        # Replace stale sessions after a crash. The lock prevents two publishers.
        temp = directory / secrets.token_hex(16)
        try:
            with temp.open("xb") as f:
                f.write(receiver.encode([listener.getsockname()[1], key.hex()]))
            temp.replace(session)
            yield listener, key
        finally:
            for path in (temp, session):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


def serve_one(listener, key):
    try:
        sock, _ = listener.accept()
    except TimeoutError:
        return
    with sock:
        try:
            handle(sock, key)
        except (OSError, ValueError):
            print("通信が中断しました．実行結果は履歴で確認してください．", file=sys.stderr)


def start():
    issue = protection.warning()
    if issue or receiver.enabled():
        print(issue or "送信側の端末では受信できません．受信専用の端末を開いてください．", file=sys.stderr)
        return 1
    try:
        with listen() as (listener, key):
            print("依頼を受け付けています．処理が終わってから Ctrl+C で停止してください．", flush=True)
            while True:
                serve_one(listener, key)
    except KeyboardInterrupt:
        print("受信を停止しました．処理中に停止した場合は履歴と対象を確認してください．")
        return 0
    except access.Busy:
        print("このフォルダでは既に受信中です．", file=sys.stderr)
    except (ValueError, OSError, sqlite3.Error):
        print("受信を開始または継続できません．通信とフォルダの権限を確認してください．", file=sys.stderr)
    return 1
