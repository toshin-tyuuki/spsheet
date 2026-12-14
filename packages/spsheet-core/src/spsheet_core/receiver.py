"""Optional local transport. Only JSON data crosses the process boundary."""
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import sys

from . import projects, protection

HOST = "127.0.0.1"
FOLDER = Path(".spsheet-receiver")
SESSION = FOLDER / "session.json"
LIMIT = 4_000_000


def enabled():
    # An invalid value must never switch the sender back to local credentials.
    return "SPSHEET_RECEIVER" in os.environ


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def receive(stream):
    data = stream.readline(LIMIT + 1)
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise ValueError
    return data[:-1]


def mac(key, data):
    return hmac.digest(key, data, "sha256")


def submit(request):
    issue = protection.warning()
    if issue or os.environ.get("SPSHEET_RECEIVER") != "1":
        print(issue or "受信方式の設定を確認してください．", file=sys.stderr)
        return 1
    sent = False
    try:
        raw = encode(request)
        if len(raw) + 1 > LIMIT:
            raise ValueError
        projects.direct(FOLDER)
        with projects.direct(SESSION).open("rb") as f:
            port, token = json.loads(f.read(512))
        key = bytes.fromhex(token)
        if type(port) is not int or not 0 < port < 65536 or len(key) != 32:
            raise ValueError
        with socket.create_connection((HOST, port), timeout=5) as sock, sock.makefile("rb") as stream:
            # Prove the listener knows this session before disclosing the request.
            challenge = secrets.token_bytes(32)
            sock.sendall(challenge)
            nonce = stream.read(32)
            if len(nonce) != 32 or not hmac.compare_digest(
                    stream.read(32), mac(key, b"server" + challenge + nonce)):
                raise ValueError
            sent = True
            sock.sendall(mac(key, b"request" + nonce + raw) + raw + b"\n")
            sock.settimeout(3600)
            signature = stream.read(32)
            response = receive(stream)
            if not hmac.compare_digest(signature, mac(key, b"result" + nonce + response)):
                raise ValueError
            code, message = json.loads(response)
            if type(code) is not int or code not in range(5) or not isinstance(message, str):
                raise ValueError
            print(message, file=sys.stdout if code == 0 else sys.stderr)
            return code
    except (OSError, ValueError, TypeError, RecursionError, KeyboardInterrupt):
        if sent:
            print("受信側の結果を確認できません．再送せず，履歴と対象を確認してください．", file=sys.stderr)
            return 3
        print("依頼は未送信です．受信側の設定と spsheet-auto start の起動状態を確認してください．", file=sys.stderr)
        return 1
