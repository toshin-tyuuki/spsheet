"""Keep personal saves outside the workspace and attest each deliberate release."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3

from spsheet_core import access, projects


def _encode(payload):
    return (json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def _home():
    folder = projects.direct(access.home())
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def save_private(payload):
    folder = projects.direct(_home() / "private")
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / f"cells-{projects.timestamp()}-{secrets.token_hex(6)}.json"
    with path.open("xb") as output:
        output.write(_encode(payload))
    return path


def shared_path(project, name):
    # Validate the whole hierarchy again at use, including projects created by older versions.
    root = projects.project(project.name)
    folder = projects.direct(root / "shared")
    return projects.json_path(folder.parent, "shared", name)


def _registry():
    return closing(sqlite3.connect(projects.direct(_home() / "releases.sqlite")))


def _identity(path, book):
    return os.path.normcase(str(path.absolute())), book


def publish(project, payload, *, name=None, prefix="cells"):
    """Publish the confirmed in-memory snapshot. Never copy from a user-selected path."""
    name = name or f"{prefix}-{projects.timestamp()}-{secrets.token_hex(5)}.json"
    path = shared_path(project, name)
    path.parent.mkdir(exist_ok=True)
    raw = _encode(payload)
    digest = hashlib.sha256(raw).hexdigest()
    created = False
    with _registry() as db:
        try:
            db.execute("CREATE TABLE IF NOT EXISTS releases (path TEXT PRIMARY KEY, book TEXT, digest TEXT)")
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT INTO releases VALUES (?,?,?)", (*_identity(path, payload["spreadsheet_id"]), digest))
            except sqlite3.IntegrityError:
                raise FileExistsError from None
            # A failed exclusive create rolls back the receipt. Never replace an existing result.
            with path.open("xb") as output:
                created = True
                output.write(raw)
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            if created:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise
    return path


def read_shared(path, book):
    """Check the same bytes that will be parsed, even if a file is replaced afterwards."""
    try:
        path = shared_path(path.parent.parent, path.name)
        with _registry() as db:
            receipt = db.execute("SELECT digest FROM releases WHERE path=? AND book=?",
                                 _identity(path, book)).fetchone()
        if receipt and path.is_file() and path.stat().st_nlink == 1:
            data = path.read_bytes()
            if receipt[0] == hashlib.sha256(data).hexdigest():
                return data
    except (OSError, sqlite3.Error, ValueError):
        pass
    raise ValueError("共有記録と照合できません．共有時と同じ実行ユーザーで，同じ案件の元のファイルを指定してください．")
