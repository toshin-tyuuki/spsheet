"""Keep personal saves outside the workspace and attest each deliberate release."""
import hashlib
import base64
import json
import os
from pathlib import Path
import secrets
import sqlite3

from spsheet_core import access, json_bytes, projects

from .gas_records import _has_table, _home, _readonly_row, _registry, _registry_readonly, gas_project_id


def _encode(payload):
    return json_bytes(payload, indent=2, allow_nan=False) + b"\n"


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


def _name_index(db, identity):
    return {slot: json.loads(entries) for slot, entries in db.execute(
        "SELECT slot, entries FROM name_index WHERE project=?", (identity,))}


def _create_key_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS name_index (project TEXT, slot TEXT, entries TEXT, PRIMARY KEY(project, slot))")


def _identity(path, book):
    return os.path.normcase(str(path.absolute())), book


PROJECT_ID_FILE = ".spsheet-project-id"


def _pseudonym_identity(db, project):
    """A stable, non-secret project ID kept inside the project folder, so renaming or moving the
    folder keeps the same key. Absolute-path registry rows are moved by the migration script."""
    root = projects.project(project.name)
    marker = projects.direct(root / PROJECT_ID_FILE)
    if marker.exists() and marker.stat().st_nlink != 1:
        raise ValueError("仮名生成情報にハードリンクは使えません．")
    try:
        identity = marker.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        identity = ""
    if not identity.startswith("project-") or not identity[8:].isalnum():
        candidate = "project-" + secrets.token_hex(16)
        try:
            with open(projects.direct(marker), "x", encoding="ascii", newline="\n") as out:
                out.write(candidate + "\n")
            identity = candidate
        except FileExistsError:
            identity = projects.direct(marker).read_text(encoding="ascii").strip()
            if not identity.startswith("project-") or not identity[8:].isalnum():
                raise ValueError("仮名生成情報のIDファイル形式が正しくありません．") from None
    return identity


def _pseudonym_identity_readonly(project):
    """The existing project identity without writing the marker.

    A project whose registry rows are still keyed by absolute path has no
    marker identity here; scripts/migrate_history.py moves those rows."""
    root = projects.project(project.name)
    marker = projects.direct(root / PROJECT_ID_FILE)
    if marker.exists():
        if marker.stat().st_nlink != 1:
            raise ValueError("仮名生成情報にハードリンクは使えません．")
        identity = marker.read_text(encoding="ascii").strip()
        if not identity.startswith("project-") or not identity[8:].isalnum():
            raise ValueError("仮名生成情報のIDファイル形式が正しくありません．")
        return identity
    raise ValueError("仮名生成情報がありません．")


def project_pseudonyms(project, *, create=True):
    """The labels used for this project's limited structures and shared Apps Script sources.

    The key stays with the executor: AI tools cannot read it, so a label cannot be matched against a
    guessed name. Each project, identified by the ID in its folder, has its own key.

    create=False resolves the existing key and index through a read-only registry open:
    no home, database file, table, key row or marker file is created, and a project with
    no key yet is refused with ValueError instead of being registered.
    """
    from .redact import Pseudonyms

    if not create:
        identity = _pseudonym_identity_readonly(project)
        try:
            with _registry_readonly() as db:
                if not _has_table(db, "project_keys"):
                    raise ValueError("仮名生成情報がありません．")
                row = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
                if row is None:
                    raise ValueError("仮名生成情報がありません．")
                names = Pseudonyms(row[0])
                if _has_table(db, "name_index"):
                    names.index = _name_index(db, identity)
        except sqlite3.Error:
            raise ValueError("仮名生成情報がありません．") from None
        return names

    with _registry() as db:
        identity = _pseudonym_identity(db, project)
        with db:
            _create_key_tables(db)
            db.execute("INSERT OR IGNORE INTO project_keys VALUES (?,?)", (identity, secrets.token_bytes(32)))
        key, = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        names = Pseudonyms(key)
        names.index = _name_index(db, identity)
    return names


def save_index(project, names):
    with _registry() as db, db:
        identity = _pseudonym_identity(db, project)
        db.executemany("INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                       ((identity, slot, json.dumps(names.index[slot])) for slot in names.updated))


def export_project_pseudonyms(project):
    """Export only the secret key and hashed lookup index needed to reproduce labels."""
    with _registry() as db:
        identity = _pseudonym_identity(db, project)
        if not _has_table(db, "project_keys"):
            raise ValueError("この案件には仮名生成情報がありません．")
        row = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("この案件には仮名生成情報がありません．")
        entries = dict(db.execute("SELECT slot, entries FROM name_index WHERE project=?", (identity,)))
    return _encode({
        "format_version": 1,
        "key": base64.b64encode(row[0]).decode("ascii"),
        "index": {slot: json.loads(value) for slot, value in entries.items()},
    })


def import_project_pseudonyms(project, raw):
    """Install a validated portable bundle only into a project with no pseudonym key."""
    try:
        data = json.loads(raw)
        key = base64.b64decode(data["key"], validate=True)
        index = data["index"]
        if (set(data) != {"format_version", "key", "index"} or data["format_version"] != 1
                or len(key) != 32 or not isinstance(index, dict)
                or any(not isinstance(slot, str) or not isinstance(entries, dict)
                       # None marks a folded name shared by several entries (see Pseudonyms.remember).
                       or any(not isinstance(digest, str) or not (label is None or isinstance(label, str))
                              for digest, label in entries.items())
                       for slot, entries in index.items())):
            raise ValueError
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise ValueError("仮名生成情報のファイル形式が正しくありません．") from None

    with _registry() as db, db:
        identity = _pseudonym_identity(db, project)
        _create_key_tables(db)
        existing = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        if existing and existing[0] != key:
            raise ValueError("この案件には別の仮名生成情報があり，上書きできません．")
        if not existing:
            db.execute("INSERT INTO project_keys VALUES (?,?)", (identity, key))
        # The same key again: merge the lookup index, refusing any entry that disagrees.
        current = _name_index(db, identity)
        for slot, entries in index.items():
            merged = dict(current.get(slot, {}))
            if any(digest in merged and merged[digest] != label for digest, label in entries.items()):
                raise ValueError("取り込むファイルとこの案件で，仮名の対応が一致しません．")
            merged.update(entries)
            db.execute("INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                       (identity, slot, json.dumps(merged, ensure_ascii=False)))



def publish_bytes(path, raw, publisher, *, _state=None):
    """Finish expensive work privately. Link is atomic, same-volume and never overwrites."""
    folder = projects.direct(_home() / "release-staging")
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.stat().st_dev != path.parent.stat().st_dev:
        raise ValueError("共有先と非公開の準備場所は同じボリュームに置いてください．")
    staged = folder / secrets.token_hex(16)
    digest = hashlib.sha256(raw).hexdigest()

    def expose():
        if _state is not None:
            _state["exposure_started"] = True
        os.link(staged, path)

    def publish():
        if publisher:
            publisher(path, digest, expose)
        else:
            expose()

    projects.publish_staged(staged, raw, publish, mode=0o600)


def publish(project, payload, *, name=None, prefix="cells", publisher=None):
    """Publish the confirmed in-memory snapshot. Never copy from a user-selected path."""
    name = name or f"{prefix}-{projects.timestamp()}-{secrets.token_hex(5)}.json"
    path = shared_path(project, name)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    raw = _encode(payload)
    digest = hashlib.sha256(raw).hexdigest()
    with _registry() as db:
        try:
            db.execute("CREATE TABLE IF NOT EXISTS releases (path TEXT PRIMARY KEY, book TEXT, digest TEXT)")
            identity = _identity(path, payload["spreadsheet_id"])

            def forget_pending():
                db.execute("DELETE FROM pending_cells WHERE path=?", identity[:1])
                db.commit()

            db.execute("BEGIN IMMEDIATE")
            if os.path.lexists(path) or db.execute("SELECT 1 FROM releases WHERE path=?", identity[:1]).fetchone():
                raise FileExistsError
            db.execute("CREATE TABLE IF NOT EXISTS pending_cells(path TEXT PRIMARY KEY)")
            try:
                db.execute("INSERT INTO pending_cells VALUES (?)", identity[:1])
            except sqlite3.IntegrityError:
                raise FileExistsError from None
            db.commit()
            state = {"exposure_started": False}
            try:
                publish_bytes(path, raw, publisher, _state=state)
            except BaseException:
                # A confirmed pre-visibility failure or abort does not consume a requested name.
                started = state["exposure_started"] or (
                    publisher is not None
                    and (getattr(publisher, "visible", False) or getattr(publisher, "exposure_started", False))
                )
                if not started and not os.path.lexists(path):
                    forget_pending()
                raise
            try:
                db.execute("INSERT INTO releases VALUES (?,?,?)", (*identity, digest))
                forget_pending()
            except BaseException:
                # The file is already visible but has no confirmed receipt. Withdraw
                # exactly the bytes just published and release the pending name, so
                # no unattested file or stuck pending row remains; if the withdrawal
                # itself cannot be confirmed, the pending row stays as the marker.
                db.rollback()
                withdrawn = False
                try:
                    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                        path.unlink()
                        withdrawn = True
                except OSError:
                    pass
                if withdrawn:
                    if publisher is not None and getattr(publisher, "visible", False):
                        try:
                            publisher.visible = False
                        except Exception:
                            pass
                    try:
                        forget_pending()
                    except BaseException:
                        db.rollback()
                raise
        except BaseException:
            db.rollback()
            raise
    return path


def read_shared(path, book):
    """Check the same bytes that will be parsed, even if a file is replaced afterwards.

    Read-only: a missing registry or releases table is simply no receipt, so
    verifying an unshared file creates no home, database file or table.
    """
    try:
        path = shared_path(path.parent.parent, path.name)
        receipt = _readonly_row("releases", "SELECT digest FROM releases WHERE path=? AND book=?",
                                _identity(path, book))
        if receipt and path.is_file() and path.stat().st_nlink == 1:
            data = path.read_bytes()
            if receipt[0] == hashlib.sha256(data).hexdigest():
                return data
    except (OSError, sqlite3.Error, ValueError):
        pass
    raise ValueError("共有記録と照合できません．共有時と同じ実行ユーザーで，同じ案件の元のファイルを指定してください．")


def verify_shared(project, name, book, *, kind="cells", store=None):
    """Independently verify one published cells/header file from local public evidence only."""
    from spsheet_core import outcome
    from . import structure

    path = shared_path(project, name)
    if kind == "header" and not outcome.HEADER_NAME.fullmatch(path.name):
        raise ValueError("指定した行の共有ファイル名が形式に一致しません．")
    raw = read_shared(path, book)
    digest = hashlib.sha256(raw).hexdigest()
    doc = structure.parse_reviewed_cells_document(raw, book)
    try:
        with access.read_history(store) as db:
            rows = db.execute(
                "SELECT state, digest, scope FROM publication_intents WHERE project_id=? AND locator=?",
                (gas_project_id(project, create=False), f"shared/{path.name}"),
            ).fetchall()
    except sqlite3.Error:
        raise ValueError("共有履歴を照合できません．") from None
    if (len(rows) != 1 or rows[0][:2] != ("CONFIRMED", digest)
            or rows[0][2] not in ((kind,) if kind else ("cells", "header"))):
        raise ValueError("履歴DBの共有の証跡と一致しません．")
    return path, digest, doc
