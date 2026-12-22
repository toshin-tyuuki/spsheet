"""Optional local transport. Only JSON data crosses the process boundary."""

import hmac
import json
import os
import re
import secrets
import socket
import sys
from pathlib import Path

from . import column_number, feedback, json_bytes, outcome, projects, protection

HOST = "127.0.0.1"
FOLDER = Path(".spsheet-receiver")
SESSION = FOLDER / "session.json"
LIMIT = 4_000_000


def enabled():
    # An invalid value must never switch the sender back to local credentials.
    return "SPSHEET_RECEIVER" in os.environ


def encode(value):
    return json_bytes(value, separators=(",", ":"), allow_nan=False)


def receive(stream):
    data = stream.readline(LIMIT + 1)
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise ValueError
    return data[:-1]


def mac(key, data):
    return hmac.digest(key, data, "sha256")


def _session():
    projects.direct(FOLDER)
    with projects.direct(SESSION).open("rb") as f:
        port, token = json.loads(f.read(512))
    key = bytes.fromhex(token)
    if type(port) is not int or not 0 < port < 65536 or len(key) != 32:
        raise ValueError
    return port, key


def _authenticate(sock, stream, key):
    # Prove the listener knows this session before disclosing the request.
    challenge = secrets.token_bytes(32)
    sock.sendall(challenge)
    nonce = stream.read(32)
    if len(nonce) != 32 or not hmac.compare_digest(stream.read(32), mac(key, b"server" + challenge + nonce)):
        raise ValueError
    return nonce


def _exchange(sock, stream, key, nonce, raw, timeout):
    sock.sendall(mac(key, b"request" + nonce + raw) + raw + b"\n")
    sock.settimeout(timeout)
    signature = stream.read(32)
    response = receive(stream)
    if not hmac.compare_digest(signature, mac(key, b"result" + nonce + response)):
        raise ValueError
    code, message = json.loads(response)
    if type(code) is not int or code not in range(5) or not isinstance(message, str):
        raise ValueError
    return code, message


def check_receiver():
    """Check the configured receiver without submitting a spreadsheet request."""
    issue = protection.warning()
    if issue:
        print("実行前フックの保護状態を確認してください．", file=sys.stderr)
        return 1
    try:
        port, key = _session()
    except OSError, ValueError, TypeError, RecursionError:
        print(
            "受信側の接続設定を読めません．受信プロセスの起動状態と共有フォルダの権限を確認してください．",
            file=sys.stderr,
        )
        return 1

    try:
        if _probe(port, key, {"health": True}) != (0, "受信側は応答しています．"):
            raise ValueError
    except OSError, ValueError, TypeError, RecursionError:
        print(
            "受信側から正しい応答を確認できません．受信プロセスの起動状態，両者の作業フォルダ，通信フォルダの権限を確認してください．",
            file=sys.stderr,
        )
        return 1
    print("受信側に接続できました．Googleの鍵，共有権限，実シートへの接続は検査していません．")
    return 0


def _probe(port, key, request):
    with socket.create_connection((HOST, port), timeout=5) as sock, sock.makefile("rb") as stream:
        nonce = _authenticate(sock, stream, key)
        return _exchange(sock, stream, key, nonce, encode(request), 5)


def _validate_cell_positions(proposals, positions):
    """Accept only cells attributed to the first proposal containing them on that sheet."""
    proposals = tuple(proposals)
    for pair in positions:
        index, address = pair
        match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,9})", address) if isinstance(address, str) else None
        if type(index) is not int or match is None or not 1 <= index <= len(proposals):
            raise ValueError
        row, col = int(match.group(2)), column_number(match.group(1))
        area = proposals[index - 1]

        def contains(item):
            return item.first_row <= row <= item.last_row and item.first_col <= col <= item.last_col

        if not contains(area):
            raise ValueError
        target = area.sheet or area.sheet_id
        if any((item.sheet or item.sheet_id) == target and contains(item) for item in proposals[: index - 1]):
            raise ValueError


def submit(request, *, proposals=()):
    ref = outcome.request_ref.get()

    def fail(status, *, stage=None):
        # JSON mode returns the settled Outcome; text mode has only a code.
        return outcome.Outcome(status, stage=stage) if ref else outcome.RESULTS[status][0]

    issue = protection.warning()
    if issue or os.environ.get("SPSHEET_RECEIVER") != "1":
        print(issue or "受信プロセスの設定を確認してください．", file=sys.stderr)
        return fail("not_sent")
    sent = False
    try:
        # Every business request travels in this version's envelope; text display only changes
        # what comes back. A local reference ties the receiver's history to this request.
        envelope = {
            "schema": outcome.SCHEMA,
            "request_ref": ref or "R-" + secrets.token_hex(16),
            "payload": request,
            **({} if ref else {"text": True}),
        }
        raw = encode(envelope)
        if len(raw) + 1 > LIMIT:
            if not ref:
                print("依頼が大きすぎるため送っていません．範囲を分けて依頼してください．", file=sys.stderr)
            return fail("not_sent")
        port, key = _session()
        # A receiver from another version must refuse before the request is disclosed.
        if _probe(port, key, {"capabilities": True}) != (0, outcome.SCHEMA):
            if not ref:
                print(
                    "受信側の版が異なります．依頼は送っていません．送信側と受信側を同じ版で起動し直してください．",
                    file=sys.stderr,
                )
            return fail("unsupported")
        with socket.create_connection((HOST, port), timeout=5) as sock, sock.makefile("rb") as stream:
            nonce = _authenticate(sock, stream, key)
            sent = True
            code, message = _exchange(sock, stream, key, nonce, raw, 3600)
            if ref:
                result = json.loads(message)
                if (
                    not isinstance(result, dict)
                    or result.get("status") not in outcome.RESULTS
                    or result.get("schema") != outcome.SCHEMA
                ):
                    raise ValueError
                write = request.get("write", {})
                # An undo request carries no proposal: its operation count
                # is known only on the receiver side, so feedback targets
                # cannot be bounded here.
                operation_count = None if "undo_ref" in request else len(write.get("changes", write.get("edits", [])))
                message_targets = operation_count if "write" in request or "undo_ref" in request else len(proposals)
                feedback_items = result.get("feedback")
                if "feedback" in result:
                    try:
                        feedback.validate(feedback_items)
                        if message_targets is not None and any(
                            item["target"] > message_targets for item in feedback_items
                        ):
                            raise ValueError
                    except (ValueError, TypeError) as exc:
                        from . import access

                        access.record_error(exc, stage="reconcile")
                        result = {key: value for key, value in result.items() if key != "feedback"}
                        feedback_items = None
                value = outcome.Outcome(
                    result["status"],
                    selected_count=result.get("selected_count"),
                    unselected_count=result.get("unselected_count"),
                    grant_result=result.get("grant_result"),
                    release_handle=result.get("release_handle"),
                    public_artifact_ref=result.get("public_artifact_ref"),
                    reason=result.get("reason"),
                    stage=result.get("stage"),
                    proposed_count=result.get("proposed_count"),
                    denied_cells=result.get("denied_cells"),
                    feedback=feedback_items,
                    denied_ops=result.get("denied_ops"),
                    skipped_cells=result.get("skipped_cells"),
                    applied_ops=result.get("applied_ops"),
                )
                if result.get("safe_next") == "correct_arguments" or (
                    operation_count is not None
                    and (value.applied_ops or value.denied_ops)
                    and value.proposed_count != operation_count
                ):
                    raise ValueError
                if value.denied_cells or value.skipped_cells:
                    if request.get("read") not in ("cells", "header"):
                        raise ValueError
                    _validate_cell_positions(proposals, (value.denied_cells or []) + (value.skipped_cells or []))
                if value.code != code or value.project("read" if "read" in request else "write", ref) != result:
                    raise ValueError
                return value
            print(message, file=sys.stdout if code == 0 else sys.stderr)
            return code
    except OSError, ValueError, TypeError, RecursionError, KeyboardInterrupt:
        if sent:
            print("受信側の結果を確認できません．再送せず，履歴と対象を確認してください．", file=sys.stderr)
            return fail("unknown", stage="reconcile")
        print("依頼は未送信です．受信側の状態を確認できません．処理中の可能性もあります．", file=sys.stderr)
        return fail("connection_unconfirmed")
