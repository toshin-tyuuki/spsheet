"""Single-request loopback receiver started by a human in a trusted checkout."""

import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
from contextlib import contextmanager

from spsheet_core import access, feedback, outcome, projects, protection, receiver
from spsheet_get import execution
from spsheet_write import changes, cli


class _InvalidRequest(ValueError):
    """Validation error before any store, network, or filesystem side effect."""


TEXT_UNKNOWN = "受信側で処理を確定できませんでした．再送せず，履歴と対象を確認してください．"


def dispatch(request):
    """Answer probes, and run a business request only inside an envelope of this version.

    A request without the envelope comes from another version, so it is refused before any
    store, network or filesystem access, whichever display format the sender asked for.
    """
    if type(request) is not dict:
        raise ValueError
    keys = request.keys()
    if keys == {"health"} and request["health"] is True:
        return 0, "受信側は応答しています．"
    if keys == {"capabilities"} and request["capabilities"] is True:
        return 0, outcome.SCHEMA
    if keys not in ({"schema", "request_ref", "payload"}, {"schema", "request_ref", "payload", "text"}):
        raise ValueError
    ref, payload, text = request["request_ref"], request["payload"], request.get("text", False)
    if (
        request["schema"] != outcome.SCHEMA
        or type(text) is not bool
        or type(payload) is not dict
        or payload.keys()
        not in ({"read", "args"}, {"write", "review", "project", "file"}, {"undo_ref", "review", "project", "file"})
    ):
        raise ValueError
    command = "read" if "read" in payload else "write"
    outcome.Outcome("invalid").project(command, ref)  # Validate before executing.
    messages = []
    with outcome.request_ref.set(ref), feedback.messages.set(None):
        try:
            result = _execute(payload, messages.append)
            if type(result) is int:  # A plain exit path settled no Outcome.
                result = outcome._from_exit_code(result)
        except _InvalidRequest:
            result = outcome.Outcome("invalid")
            messages[:] = ["依頼の形式，案件名，保存先を確認してください．"]
        except Exception as exc:
            # After validation an unexpected failure cannot prove no side effect.
            # A failure after settlement is guarded inside the executing path
            # and returns its Outcome instead of reaching here.
            access.record_error(exc, stage="execute")
            result = outcome.Outcome("unknown", reason=outcome.reason_for(exc), stage="execute")
            messages[:] = [TEXT_UNKNOWN]
        outcome.attach_feedback(result)
    # Display text goes to a person's terminal only when asked; the AI's channel gets the projection.
    return result.code, "\n".join(messages) if text else receiver.encode(result.project(command, ref)).decode()


def _execute(payload, report):
    def collect(message, **_kwargs):
        report(message)

    if "read" in payload:
        kind = payload["read"]
        try:
            _, args = execution.read_request(kind, payload["args"])
        except (ValueError, TypeError, RecursionError, KeyError, OSError) as exc:
            raise _InvalidRequest from exc
        return access.run(lambda store: execution.execute(store, kind, args, report=collect), report=collect)
    if "undo_ref" in payload:
        # Only the original request reference crosses; the undo proposal and
        # its recorded values are built and reviewed on this side.
        ref = payload["undo_ref"]
        if (
            payload["review"] is not True
            or payload["project"] is not None
            or payload["file"] is not None
            or not isinstance(ref, str)
            or not re.fullmatch(r"R-[0-9a-f]{32}", ref)
        ):
            raise _InvalidRequest
        return cli.execute_undo_local(request_ref=ref, report=collect)
    try:
        project = payload["project"]
        if project is not None:
            projects.project_name(project)
        file = payload["file"]
        if file is not None:
            access.proposal_location(project, file)
        if type(payload["review"]) is not bool:
            raise ValueError
        proposal = changes.plan_from_obj(payload["write"])
    except (ValueError, TypeError, RecursionError, KeyError, OSError) as exc:
        raise _InvalidRequest from exc
    return cli.execute_local(proposal, require_review=payload["review"], project=project, report=collect, file=file)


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
        except ValueError, TypeError, RecursionError, KeyError, OSError:
            print("依頼を受け付けられませんでした．", file=sys.stderr)
            result = (1, "依頼の形式，案件名，保存先を確認してください．")
        response = receiver.encode(result)
        sock.sendall(receiver.mac(key, b"result" + nonce + response) + response + b"\n")


@contextmanager
def listen():
    directory = projects.direct(receiver.FOLDER)
    directory.mkdir(mode=0o700, exist_ok=True)
    with access.exclusive(directory), socket.socket() as listener:
        key = secrets.token_bytes(32)
        session = receiver.SESSION
        # Replace or remove stale sessions after a crash. The lock prevents two publishers.
        temp = directory / secrets.token_hex(16)
        try:
            listener.bind((receiver.HOST, 0))
            listener.listen(1)
            listener.settimeout(0.5)
            with open(temp, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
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
        except OSError, ValueError:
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
    except ValueError, OSError, sqlite3.Error:
        print("受信を開始または継続できません．通信とフォルダの権限を確認してください．", file=sys.stderr)
    return 1
