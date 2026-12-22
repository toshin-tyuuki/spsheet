"""Keep personal saves outside the workspace and attest each deliberate release."""

import base64
import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import suppress

from spsheet_core import access, json_bytes, projects

from .gas_records import (
    LEGACY_PSEUDONYM_MESSAGE,
    _has_table,
    _home,
    _legacy_pseudonym_keys,
    _readonly_row,
    _registry,
    _registry_readonly,
    gas_project_id,
)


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
    return {
        slot: json.loads(entries)
        for slot, entries in db.execute("SELECT slot, entries FROM name_index WHERE project=?", (identity,))
    }


def _create_key_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS name_index (project TEXT, slot TEXT, entries TEXT, PRIMARY KEY(project, slot))"
    )


# Cell releases are keyed by the marker project ID and the project-relative
# locator (shared/<name>), like GAS generations: moving or renaming the
# project folder keeps the ID and the relative position, so past receipts
# still verify. Rows keyed by the folder's absolute path exist only until
# scripts/migrate_history.py re-keys them; the body only refuses them.
_RELEASES_COLUMNS = ["project", "path", "book", "digest"]
_PENDING_COLUMNS = ["project", "path"]
_LEGACY_CELL_MESSAGE = "旧形式のセル共有記録があります．scripts/migrate_history.py で移行してください．"


def _table_columns(db, name):
    return [row[1] for row in db.execute(f'PRAGMA table_info("{name}")')]


def _legacy_cell_tables(db):
    """True when releases/pending_cells still carry the old absolute-path shape."""
    for name, columns in (("releases", _RELEASES_COLUMNS), ("pending_cells", _PENDING_COLUMNS)):
        present = _table_columns(db, name)
        if present and present != columns:
            return True
    return False


def _legacy_cell_registration():
    """Whether the existing registry still holds old-shape cell tables (read-only)."""
    try:
        with _registry_readonly() as db:
            return _legacy_cell_tables(db)
    except OSError, ValueError, sqlite3.Error:
        return False


def _cell_project_id(project, *, create):
    """The marker project ID for cell receipts; old-shape tables stop creation."""
    identity = gas_project_id(project, create=create)
    if create:
        with _registry() as db:
            if _legacy_cell_tables(db):
                raise ValueError(_LEGACY_CELL_MESSAGE)
    return identity


PROJECT_ID_FILE = projects.PROJECT_ID_FILE


def _pseudonym_identity(db, project):
    """The marker project ID (see projects.project_id), kept for the pseudonym call sites.

    A legacy absolute-path key row for this folder stops marker/key creation
    and prompts the one-shot migration, so a pre-migration run can never add
    a second key beside the legacy one. The same key already registered
    under the marker ID keeps working; the migration drops the legacy row."""
    legacy = _legacy_pseudonym_keys(db, projects.project(project.name))
    if legacy:
        try:
            identity = projects.project_id(project, create=False)
        except ValueError:
            raise ValueError(LEGACY_PSEUDONYM_MESSAGE) from None
        row = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        if row is None or any(key != row[0] for _project, key in legacy):
            raise ValueError(LEGACY_PSEUDONYM_MESSAGE)
        return identity
    return projects.project_id(project, create=True)


def _pseudonym_identity_readonly(project):
    """The existing marker project ID without writing the marker.

    A project whose registry rows are still keyed by absolute path has no
    marker identity here; scripts/migrate_history.py moves those rows."""
    return projects.project_id(project, create=False, missing_message="仮名生成情報がありません．")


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
        (key,) = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        names = Pseudonyms(key)
        names.index = _name_index(db, identity)
    return names


def save_index(project, names):
    with _registry() as db, db:
        identity = _pseudonym_identity(db, project)
        db.executemany(
            "INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
            ((identity, slot, json.dumps(names.index[slot])) for slot in names.updated),
        )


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
    return _encode(
        {
            "format_version": 1,
            "key": base64.b64encode(row[0]).decode("ascii"),
            "index": {slot: json.loads(value) for slot, value in entries.items()},
        }
    )


def import_project_pseudonyms(project, raw):
    """Install a validated portable bundle only into a project with no pseudonym key."""
    try:
        data = json.loads(raw)
        key = base64.b64decode(data["key"], validate=True)
        index = data["index"]
        if (
            set(data) != {"format_version", "key", "index"}
            or data["format_version"] != 1
            or len(key) != 32
            or not isinstance(index, dict)
            or any(
                not isinstance(slot, str)
                or not isinstance(entries, dict)
                # None marks a folded name shared by several entries (see Pseudonyms.remember).
                or any(
                    not isinstance(digest, str) or not (label is None or isinstance(label, str))
                    for digest, label in entries.items()
                )
                for slot, entries in index.items()
            )
        ):
            raise ValueError
    except ValueError, TypeError, KeyError, json.JSONDecodeError:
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
            db.execute(
                "INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                (identity, slot, json.dumps(merged, ensure_ascii=False)),
            )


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
    identity = (_cell_project_id(project, create=True), f"shared/{path.name}", payload["spreadsheet_id"])
    with _registry() as db:
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS releases (
                project TEXT NOT NULL, path TEXT NOT NULL, book TEXT, digest TEXT,
                PRIMARY KEY(project,path))""")

            def forget_pending():
                db.execute("DELETE FROM pending_cells WHERE project=? AND path=?", identity[:2])
                db.commit()

            db.execute("BEGIN IMMEDIATE")
            if (
                os.path.lexists(path)
                or db.execute("SELECT 1 FROM releases WHERE project=? AND path=?", identity[:2]).fetchone()
            ):
                raise FileExistsError
            db.execute("""CREATE TABLE IF NOT EXISTS pending_cells (
                project TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY(project,path))""")
            try:
                db.execute("INSERT INTO pending_cells VALUES (?,?)", identity[:2])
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
                if not started:
                    with suppress(OSError):  # An unreadable name stays pending.
                        if projects.missing(path):
                            forget_pending()
                raise
            try:
                db.execute("INSERT INTO releases VALUES (?,?,?,?)", (*identity, digest))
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


def reconcile_pending_cells(store, project):
    """Settle pending_cells rows a process death during publish() left behind.

    Called at the start of the next share, after the history intents are
    settled (see publication.reconcile_pending), under the same execution
    lock. A row is completed only when the pending row, the single history
    intent for the same locator, the recording book and the placed file all
    agree: the releases row is then supplemented and the pending row
    deleted. A pending row whose file never appeared is deleted alone only
    when the history side has not confirmed publication for the locator.
    Anything else -- a mismatch, or information needed to judge that was
    never saved -- is left untouched so verification keeps refusing it.
    Best effort: an unreadable registry or history settles nothing.
    """
    try:
        identity = gas_project_id(project, create=False)
        with _registry_readonly() as db:
            if _legacy_cell_tables(db):
                return
            if (
                _table_columns(db, "pending_cells") != _PENDING_COLUMNS
                or _table_columns(db, "releases") != _RELEASES_COLUMNS
            ):
                return
            pending = db.execute(
                "SELECT p.path,r.path IS NOT NULL,r.book,r.digest FROM pending_cells p "
                "LEFT JOIN releases r ON r.project=p.project AND r.path=p.path WHERE p.project=? ORDER BY p.path",
                (identity,),
            ).fetchall()
    except OSError, ValueError, sqlite3.Error:
        return
    for locator, released, book, digest in pending:
        try:
            _reconcile_pending_cell(store, project, identity, locator, (book, digest) if released else None)
        except OSError, ValueError, sqlite3.Error:
            pass  # Left pending for the next share to reconcile.


def _drop_staged_link(path):
    """Remove the staged name of a published file when publish_bytes stopped before its cleanup."""
    if path.stat().st_nlink == 1:
        return
    folder = projects.direct(_home() / "release-staging")
    for staged in folder.iterdir() if folder.is_dir() else ():
        if staged.is_file() and not staged.is_symlink() and staged.samefile(path):
            staged.unlink()


def _reconcile_pending_cell(store, project, identity, locator, recorded):
    folder_name, separator, filename = locator.partition("/")
    if separator != "/" or folder_name != "shared" or not filename or "/" in filename:
        return
    path = shared_path(project, filename)
    rows = store.db.execute(
        "SELECT i.scope,i.digest,i.state,a.book FROM publication_intents i "
        "LEFT JOIN attempts a ON a.attempt_id=i.attempt_id "
        # An aborted share published nothing and freed its name for a later one.
        "WHERE i.project_id=? AND i.locator=? AND i.state<>'ABORTED'",
        (identity, locator),
    ).fetchall()
    complete = None  # (book, digest) to record; None means delete the pending row only.
    if projects.missing(path):
        if recorded is not None or any(state == "CONFIRMED" for _scope, _digest, state, _book in rows):
            return
    else:
        if path.is_symlink() or path.is_junction() or not path.is_file():
            return
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if len(rows) != 1:
            return
        scope, intent_digest, state, book = rows[0]
        if scope not in ("cells", "header") or intent_digest != digest or not book:
            return
        if state not in ("PENDING", "CONFIRMED"):
            return
        try:
            placed_book = json.loads(data)["spreadsheet_id"]
        except ValueError, TypeError, KeyError:
            return
        if placed_book != book:
            return
        if recorded is not None:
            if recorded != (book, digest):
                return
        else:
            complete = (book, digest)
        _drop_staged_link(path)
        if path.stat().st_nlink != 1:
            return
    with _registry() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM pending_cells WHERE project=? AND path=?", (identity, locator)).fetchone():
            return
        if complete is not None:
            book, digest = complete
            db.execute("INSERT INTO releases VALUES (?,?,?,?)", (identity, locator, book, digest))
        db.execute("DELETE FROM pending_cells WHERE project=? AND path=?", (identity, locator))


def read_shared(path, book):
    """Check the same bytes that will be parsed, even if a file is replaced afterwards.

    Read-only: a missing registry or releases table is simply no receipt, so
    verifying an unshared file creates no home, database file or table.
    """
    if _legacy_cell_registration():
        raise ValueError(_LEGACY_CELL_MESSAGE)
    try:
        path = shared_path(path.parent.parent, path.name)
        receipt = _readonly_row(
            "releases",
            "SELECT digest FROM releases WHERE project=? AND path=? AND book=?",
            (_cell_project_id(path.parent.parent, create=False), f"shared/{path.name}", book),
        )
        if receipt and path.is_file() and path.stat().st_nlink == 1:
            data = path.read_bytes()
            if receipt[0] == hashlib.sha256(data).hexdigest():
                return data
    except OSError, sqlite3.Error, ValueError:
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
    identity = gas_project_id(project, create=False)
    scopes = (kind,) if kind else ("cells", "header")

    def intent_rows(db):
        return db.execute(
            "SELECT state, digest, scope FROM publication_intents "
            "WHERE project_id=? AND locator=? AND state<>'ABORTED'",
            (identity, f"shared/{path.name}"),
        ).fetchall()

    try:
        with access.read_history(store) as db:
            rows = intent_rows(db)
            # A writable caller (a store was given) may settle a pending intent
            # whose placed bytes match, as the next share would. The read-only
            # path (store=None, opened mode=ro) never writes: it stays refused
            # until a share in this project reconciles it.
            if (
                store is not None
                and len(rows) == 1
                and rows[0][0] == "PENDING"
                and rows[0][1] == digest
                and rows[0][2] in scopes
            ):
                from .publication import reconcile_pending

                reconcile_pending(store, project)
                rows = intent_rows(db)
    except sqlite3.Error:
        raise ValueError("共有履歴を照合できません．") from None
    if (
        len(rows) != 1
        or rows[0][:2] != ("CONFIRMED", digest)
        or rows[0][2] not in ((kind,) if kind else ("cells", "header"))
    ):
        raise ValueError("履歴DBの共有の証跡と一致しません．")
    return path, digest, doc
