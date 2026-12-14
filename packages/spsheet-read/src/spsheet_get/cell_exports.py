"""Keep personal saves outside the workspace and attest each deliberate release."""
from contextlib import closing
import hashlib
import json
import os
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


def project_pseudonyms(project):
    """The labels used for this project's limited structures and shared Apps Script sources.

    The key stays with the executor: AI tools cannot read it, so a label cannot be matched against a
    guessed name. Each project, identified by its folder, has its own key.
    """
    from .redact import Pseudonyms

    root = projects.project(project.name)
    identity = os.path.normcase(str(root.absolute()))
    with _registry() as db:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL)")
            db.execute("INSERT OR IGNORE INTO project_keys VALUES (?,?)", (identity, secrets.token_bytes(32)))
        key, = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        db.execute("CREATE TABLE IF NOT EXISTS name_index (project TEXT, slot TEXT, entries TEXT, PRIMARY KEY(project, slot))")
        names = Pseudonyms(key)
        names.index = {slot: json.loads(entries) for slot, entries in db.execute(
            "SELECT slot, entries FROM name_index WHERE project=?", (identity,))}
    return names


def save_index(project, names):
    identity = os.path.normcase(str(projects.project(project.name).absolute()))
    with _registry() as db, db:
        db.executemany("INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                       ((identity, slot, json.dumps(names.index[slot])) for slot in names.updated))



def gas_receipt(folder, digest=None, originals=None):
    """The last confirmed manifest, bound to its destination outside the shared tree.

    originals: {file name: SHA-256 of the original bytes} the release was made from. Kept here,
    never in the shared tree: a digest of a short file can be tested against guesses.
    """
    path = os.path.normcase(str(folder.absolute()))
    with _registry() as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS gas_releases (path TEXT PRIMARY KEY, digest TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS gas_originals (path TEXT PRIMARY KEY, files TEXT)")
        if digest is not None:
            db.execute("INSERT OR REPLACE INTO gas_releases VALUES (?,?)", (path, digest))
            db.execute("DELETE FROM gas_originals WHERE path=?", (path,))
            if originals is not None:
                db.execute("INSERT INTO gas_originals VALUES (?,?)", (path, json.dumps(originals)))
        row = db.execute("SELECT digest FROM gas_releases WHERE path=?", (path,)).fetchone()
        return row[0] if row else None


def gas_originals(folder):
    path = os.path.normcase(str(folder.absolute()))
    with _registry() as db:
        db.execute("CREATE TABLE IF NOT EXISTS gas_originals (path TEXT PRIMARY KEY, files TEXT)")
        row = db.execute("SELECT files FROM gas_originals WHERE path=?", (path,)).fetchone()
    return json.loads(row[0]) if row else None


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
