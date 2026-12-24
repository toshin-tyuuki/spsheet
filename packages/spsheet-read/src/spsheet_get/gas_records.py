"""Private GAS records in the executor's releases registry.

Project/source registrations, release generations and the per-release record
of original digests plus the books shown in detail at share time live here,
beside the registry helpers they share with cell releases (same
``releases.sqlite`` file). Cell output and candidate creation both go through
this module for GAS records instead of reaching into each other's internals.
"""

import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from spsheet_core import access, projects

# Non-secret format identifier in the public manifest: that the exact set of
# spreadsheets shown in detail was recorded for this release in the executor's
# private record below. The set itself (raw spreadsheet IDs) is never written
# to the shared tree.
REVEALED_BOOKS_FORMAT = "spsheet-gas-revealed-books-v1"


class RecordRefused(ValueError):
    """A recorded GAS set cannot be used as-is; ``reason`` is an outcome code."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


def _home():
    folder = projects.direct(access.home())
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def _registry():
    return closing(sqlite3.connect(projects.direct(_home() / "releases.sqlite")))


def _registry_readonly():
    """Open the existing registry read-only: creates no home, file or table, and writes nothing.

    Mirrors access.read_history's verified-path mode=ro open. A missing or unreadable
    registry is reported as a plain ValueError, never a sqlite3 error."""
    path = projects.direct(access.home() / "releases.sqlite")
    if not path.is_file():
        raise ValueError("GASの登録記録がありません．")
    if path.stat().st_nlink != 1:
        raise ValueError("保存先にハードリンクは使えません．")
    try:
        return closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True))
    except sqlite3.Error:
        raise ValueError("GASの登録記録がありません．") from None


def _has_table(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _readonly_row(table, sql, params=(), *, missing=None):
    """One row from the read-only registry, or None when no such row exists.

    With ``missing``, a missing table or a sqlite failure raises
    ValueError(missing) instead, while a missing registry file keeps
    _registry_readonly's own message. Without it every read failure is None."""
    try:
        with _registry_readonly() as db:
            present = _has_table(db, table)
            row = db.execute(sql, params).fetchone() if present else None
    except sqlite3.Error:
        if missing is None:
            return None
        raise ValueError(missing) from None
    except OSError, ValueError:
        if missing is not None:
            raise
        return None
    if not present and missing is not None:
        raise ValueError(missing)
    return row


LEGACY_PSEUDONYM_MESSAGE = "旧形式の仮名鍵があります．scripts/migrate_history.py で移行してください．"
_MARKER_ID = re.compile(r"project-[0-9A-Za-z]+")


def _legacy_pseudonym_keys(db, root):
    """(project, key) rows still keyed by this folder's absolute path.

    Old spellings of the same folder (different case, separators or a
    resolved symlink target) name the same project, so paths are compared
    after resolution, exactly as the migration re-keys them."""
    if not _has_table(db, "project_keys"):
        return []
    target = os.path.normcase(str(root.resolve()))
    found = []
    for project, key in db.execute("SELECT project, key FROM project_keys"):
        if not isinstance(project, str) or _MARKER_ID.fullmatch(project):
            continue
        candidate = Path(project)
        if not candidate.is_absolute():
            continue
        try:
            resolved = os.path.normcase(str(candidate.resolve()))
        except OSError:
            resolved = os.path.normcase(str(candidate.absolute()))
        if resolved == target or os.path.normcase(project) == target:
            found.append((project, key))
    return found


def _legacy_pseudonym_keys_readonly(root):
    """The legacy pseudonym keys for root from a read-only registry open."""
    try:
        with _registry_readonly() as db:
            return _legacy_pseudonym_keys(db, root)
    except OSError, ValueError, sqlite3.Error:
        return []


def _legacy_gas_project_id(root):
    """The pre-migration registry ID for this folder, read without registering anything.

    Rows keyed by the folder's absolute path exist only until
    scripts/migrate_history.py re-keys them to the marker ID; the body never
    falls back to such a row, it only refuses so the migration is run first.
    """
    path = os.path.normcase(str(root.resolve(strict=True)))
    row = _readonly_row("gas_projects", "SELECT id FROM gas_projects WHERE path=?", (path,))
    return row[0] if row else None


def gas_project_id(project, *, create=True):
    """The project's GAS identity: the marker ID in its folder (projects.project_id).

    Keying by the marker instead of the folder's absolute path keeps the drop
    folder, candidates and registrations the same when the folder is moved or
    renamed. create=False reads the existing marker only: it creates no home,
    registry file or table, and no marker. An unmigrated absolute-path row
    stops creation with a migration prompt instead of orphaning the old
    drop folder behind a fresh marker.
    """
    root = projects.project(project.name)
    if not project.samefile(root):
        raise ValueError("案件フォルダが一致しません．")
    if not create:
        return projects.project_id(project, create=False, missing_message="案件のGAS登録がありません．")
    legacy = _legacy_gas_project_id(root)
    try:
        identity = projects.project_id(project, create=False)
    except ValueError:
        identity = None
    if legacy is not None and legacy != identity:
        raise ValueError("旧形式のGAS登録があります．scripts/migrate_history.py で移行してください．")
    legacy_keys = _legacy_pseudonym_keys_readonly(root)
    if legacy_keys:
        # A marker created now would mint a second pseudonym key beside the
        # legacy row and the one-shot migration could never merge the two.
        # The same key under both names is fine: the migration drops the
        # legacy row and keeps the marker identity.
        if identity is None:
            raise ValueError(LEGACY_PSEUDONYM_MESSAGE)
        row = _readonly_row("project_keys", "SELECT key FROM project_keys WHERE project=?", (identity,))
        if row is None or any(key != row[0] for _project, key in legacy_keys):
            raise ValueError(LEGACY_PSEUDONYM_MESSAGE)
        return identity
    if legacy is not None:
        return identity
    return projects.project_id(project, create=True)


def _same_folder(path, folder):
    try:
        return os.path.samefile(path, folder)
    except OSError:
        return False


def _source_mismatch():
    return RecordRefused("GASの配置フォルダと原本の登録先が一致しません．", "gas_source_mismatch")


def gas_source_id(project, sid, folder, *, register=True):
    """The registered ID of a drop folder. Another spelling of the registered path is the same folder."""
    project_id = gas_project_id(project, create=register)
    path = os.path.normcase(str(projects.direct(folder).resolve(strict=True)))
    # Each named standalone folder is its own source; the unnamed one keeps the original empty key.
    if not sid and folder.name != "独立型スクリプト":
        sid = folder.name
    if not register:
        row = _readonly_row(
            "gas_sources",
            "SELECT id, path FROM gas_sources WHERE project=? AND book=?",
            (project_id, sid or ""),
            missing="GAS原本の登録がありません．",
        )
        if not row:
            raise ValueError("GAS原本の登録がありません．")
        if row[1] != path and not _same_folder(row[1], path):
            raise _source_mismatch()
        return row[0]
    with _registry() as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS gas_sources (
            project TEXT, book TEXT, path TEXT UNIQUE NOT NULL, id TEXT UNIQUE NOT NULL,
            PRIMARY KEY(project,book))""")
        db.execute(
            "INSERT OR IGNORE INTO gas_sources VALUES (?,?,?,?)",
            (project_id, sid or "", path, "source-" + secrets.token_hex(16)),
        )
        row = db.execute(
            "SELECT id FROM gas_sources WHERE project=? AND book=? AND path=?", (project_id, sid or "", path)
        ).fetchone()
        if not row:
            # A renamed folder keeps its registration; a second folder beside the registered one does not take it over.
            old = db.execute(
                "SELECT id, path FROM gas_sources WHERE project=? AND book=?", (project_id, sid or "")
            ).fetchone()
            if not old or (os.path.lexists(old[1]) and not _same_folder(old[1], path)):
                raise _source_mismatch()
            db.execute("UPDATE gas_sources SET path=? WHERE id=?", (path, old[0]))
            row = old
        return row[0]


def gas_receipt(folder, digest=None, originals=None, revealed_books=None):
    """The last confirmed manifest, bound to its destination outside the shared tree.

    originals: {file name: SHA-256 of the original bytes} the release was made from. Kept here,
    never in the shared tree: a digest of a short file can be tested against guesses.
    revealed_books: the spreadsheets shown in detail in that release. Stored beside the digests
    in the same JSON record, so reproducing the share later needs no current setting and never
    widens the set. Releases recorded before this field existed keep the plain digests record
    and have no revealed set here.
    """
    # Keyed by the release ID (the folder name), not the absolute path, so the
    # receipt and originals record survive moving the project folder. Release
    # IDs are 128-bit random tokens; a collision would only mismatch digests.
    path = Path(folder).name
    if digest is None:
        # A plain read (verification): register nothing, create no home, file or table.
        row = _readonly_row("gas_releases", "SELECT digest FROM gas_releases WHERE path=?", (path,))
        return row[0] if row else None
    if not path:
        raise ValueError("GASの共有した版のフォルダを確認してください．")
    with _registry() as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS gas_releases (path TEXT PRIMARY KEY, digest TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS gas_originals (path TEXT PRIMARY KEY, files TEXT)")
        db.execute("INSERT OR REPLACE INTO gas_releases VALUES (?,?)", (path, digest))
        db.execute("DELETE FROM gas_originals WHERE path=?", (path,))
        if originals is not None:
            record = (
                originals if revealed_books is None else {"files": originals, "revealed_books": sorted(revealed_books)}
            )
            db.execute("INSERT INTO gas_originals VALUES (?,?)", (path, json.dumps(record)))
        row = db.execute("SELECT digest FROM gas_releases WHERE path=?", (path,)).fetchone()
        return row[0] if row else None


class _InvalidRecordedBooks:
    """Marker for a private GAS record whose revealed set must be refused, never read as old."""

    def __repr__(self):
        return "INVALID_RECORDED_BOOKS"


INVALID_RECORDED_BOOKS = _InvalidRecordedBooks()


def _gas_original_record(folder):
    """The recorded originals for one shared folder, read without registering anything.

    A missing registry, table or row is simply no record (None), exactly like an
    empty registry, and so is a stored value that is not JSON; callers distinguish
    other malformed records themselves.
    """
    path = Path(folder).name
    row = _readonly_row("gas_originals", "SELECT files FROM gas_originals WHERE path=?", (path,))
    try:
        return json.loads(row[0]) if row else None
    except TypeError, ValueError:
        return None


def gas_originals_and_books(folder):
    """(original digests, recorded revealed books) from one read of the private record.

    Only the current shape (``files`` plus a ``revealed_books`` list) carries a
    revealed set. An old plain-digests record, a malformed record and a missing
    record all return INVALID_RECORDED_BOOKS: the revealed set cannot be
    guessed, so the share must be made again. Both values come from the same
    read, at the same moment.
    """
    record = _gas_original_record(folder)
    if isinstance(record, dict) and set(record) == {"files", "revealed_books"}:
        books = record["revealed_books"]
        return record["files"], books if isinstance(books, list) else INVALID_RECORDED_BOOKS
    return record, INVALID_RECORDED_BOOKS


def gas_originals(folder):
    return gas_originals_and_books(folder)[0]


def gas_disclosed_books(folder):
    """The revealed set recorded at share time in this private record only.

    An old-format, malformed or missing record returns INVALID_RECORDED_BOOKS;
    callers must not treat it as an empty set or guess the revealed set.
    """
    return gas_originals_and_books(folder)[1]


def reproduction_books(manifest, recorded):
    """The books a candidate may show in detail: exactly the set recorded at share time.

    ``recorded`` is the private share-time record for this release: a list for a
    current-shape record (validated below), and anything else — the
    INVALID_RECORDED_BOOKS marker for an old-format, malformed or missing
    record — for a record that must be refused. The public manifest never lists
    the books; it only carries the non-secret format identifier
    ``REVEALED_BOOKS_FORMAT``. The two must agree: an old-format share has
    no recorded set and cannot be reproduced without guessing the revealed
    books, so it is refused and must be shared again. A recorded set is used
    as-is: a current setting can neither widen nor narrow it, and no reference
    detected later is added.
    """
    if (
        not isinstance(manifest, dict)
        or "revealed_books" in manifest
        or manifest.get("revealed_books_format") != REVEALED_BOOKS_FORMAT
        or not isinstance(recorded, list)
        or not all(isinstance(book, str) and book for book in recorded)
        or len(set(recorded)) != len(recorded)
    ):
        raise RecordRefused(
            "共有時の開示記録が旧形式か一致しません．GASを再共有してください．", "gas_redaction_changed"
        )
    books = frozenset(recorded)
    if manifest.get("disclosure") != "full" and books:
        raise RecordRefused("共有時に開示した参照先と共有記録が一致しません．", "gas_redaction_changed")
    return books


def gas_release(project, label, release_id, folder, digest, state, *, expected=None, activate=False):
    """Persist an immutable GAS generation and optionally make a PUBLISHED one current."""
    if (expected, state, activate) not in {
        (None, "READY", False),
        ("READY", "VISIBLE_UNCONFIRMED", False),
        ("VISIBLE_UNCONFIRMED", "PUBLISHED", True),
    }:
        raise ValueError("GASの共有状態を指定の状態に変更できません．")
    identity = gas_project_id(project)
    root = projects.project(project.name)
    folder = projects.direct(Path(folder))
    target = root / "sources" / projects.component(label) / "releases" / projects.component(release_id)
    if folder.absolute() != target.absolute():
        raise ValueError("GASの共有先が一致しません．")
    # Stored relative to the project folder, so moving the folder does not
    # strand the generation record at the old absolute path.
    path = (Path("sources") / projects.component(label) / "releases" / projects.component(release_id)).as_posix()
    with _registry() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS gas_release_generations (
            project TEXT NOT NULL, label TEXT NOT NULL, release_id TEXT NOT NULL,
            path TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY(project,label,release_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS gas_active_releases (
            project TEXT NOT NULL, label TEXT NOT NULL, release_id TEXT NOT NULL,
            PRIMARY KEY(project,label))""")
        with db:
            if expected is None:
                db.execute("BEGIN IMMEDIATE")
                unresolved = db.execute(
                    "SELECT path,state FROM gas_release_generations WHERE project=? AND label=? AND state!='PUBLISHED'",
                    (identity, label),
                )
                if any(
                    previous != "READY" or not projects.missing(root / location) for location, previous in unresolved
                ):
                    raise ValueError("共有の結果が不明な版があります．管理者に照合を依頼してください．")
                db.execute(
                    "INSERT INTO gas_release_generations VALUES (?,?,?,?,?,?)",
                    (identity, label, release_id, path, digest, state),
                )
            else:
                changed = db.execute(
                    "UPDATE gas_release_generations SET state=? WHERE project=? AND label=? "
                    "AND release_id=? AND state=? AND path=? AND digest=?",
                    (state, identity, label, release_id, expected, path, digest),
                ).rowcount
                if changed != 1:
                    raise ValueError("GASの共有状態が変わりました．")
            if activate:
                if state != "PUBLISHED":
                    raise ValueError("共有を確定する前の版は有効化できません．")
                db.execute(
                    "INSERT INTO gas_active_releases VALUES (?,?,?) ON CONFLICT(project,label) "
                    "DO UPDATE SET release_id=excluded.release_id",
                    (identity, label, release_id),
                )


def unresolved_gas_generations(project, label):
    """Non-PUBLISHED generations for one label: (release_id, path, digest, state).

    Read-only: a missing registry or table simply has no unresolved rows."""
    try:
        identity = gas_project_id(project, create=False)
    except ValueError:
        return []
    try:
        with _registry_readonly() as db:
            if not _has_table(db, "gas_release_generations"):
                return []
            return db.execute(
                "SELECT release_id,path,digest,state FROM gas_release_generations "
                "WHERE project=? AND label=? AND state!='PUBLISHED' ORDER BY release_id",
                (identity, label),
            ).fetchall()
    except OSError, ValueError, sqlite3.Error:
        return []


def discard_unpublished_gas_generation(project, label, release_id, state):
    """Drop a READY/VISIBLE_UNCONFIRMED generation and its receipt rows.

    Only for a generation whose final folder is gone: nothing is visible,
    so discarding the rows cannot hide shared files (the private archive
    copy is kept by the caller)."""
    if state not in ("READY", "VISIBLE_UNCONFIRMED"):
        raise ValueError("GASの共有状態を指定の状態に変更できません．")
    identity = gas_project_id(project)
    with _registry() as db, db:
        changed = db.execute(
            "DELETE FROM gas_release_generations WHERE project=? AND label=? AND release_id=? AND state=?",
            (identity, label, release_id, state),
        ).rowcount
        if changed != 1:
            raise ValueError("GASの共有状態が変わりました．")
        if _has_table(db, "gas_releases"):
            db.execute("DELETE FROM gas_releases WHERE path=?", (release_id,))
        if _has_table(db, "gas_originals"):
            db.execute("DELETE FROM gas_originals WHERE path=?", (release_id,))


def _recorded_originals_well_formed(raw):
    """Whether one stored gas_originals record parses as a digests record.

    Both shapes gas_receipt writes are well-formed: the current
    ``{"files": …, "revealed_books": …}`` and the older plain digests dict.
    Anything else (unparseable JSON, a non-dict, non-hex digests, or a
    revealed set that is not a list of distinct non-empty strings) is damage
    a completion must never overwrite silently.
    """
    try:
        record = json.loads(raw)
    except TypeError, ValueError:
        return False
    if not isinstance(record, dict):
        return False

    def digests(value):
        return isinstance(value, dict) and all(
            isinstance(name, str) and name and isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{64}", sha)
            for name, sha in value.items()
        )

    if set(record) == {"files", "revealed_books"}:
        books = record["revealed_books"]
        return (
            digests(record["files"])
            and isinstance(books, list)
            and all(isinstance(book, str) and book for book in books)
            and len(set(books)) == len(books)
        )
    return digests(record)


def ensure_gas_receipt(folder, digest):
    """Record the receipt digest unless a different one is already recorded.

    Completing a missing receipt must not erase the originals record a
    share already stored for this release: gas_receipt replaces that record
    with its new one, and a completion has no new originals to store. An
    existing record is therefore kept as-is, but only when it belongs to
    this generation: it must be well-formed and a generation row for this
    release must carry this same digest. A mismatched or damaged record
    refuses the completion untouched, so reconciliation stops instead of
    confirming over it. With no record there is nothing to keep, and the
    receipt is recorded on its own as before.
    """
    existing = gas_receipt(folder)
    if existing is not None:
        return existing == digest
    path = Path(folder).name
    if not path:
        raise ValueError("GASの共有した版のフォルダを確認してください．")
    with _registry() as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS gas_releases (path TEXT PRIMARY KEY, digest TEXT)")
        row = db.execute("SELECT digest FROM gas_releases WHERE path=?", (path,)).fetchone()
        if row is not None:
            return row[0] == digest
        if _has_table(db, "gas_originals"):
            original = db.execute("SELECT files FROM gas_originals WHERE path=?", (path,)).fetchone()
            if original is not None:
                if not _recorded_originals_well_formed(original[0]):
                    return False
                if not _has_table(db, "gas_release_generations"):
                    return False
                generations = [
                    found[0]
                    for found in db.execute("SELECT digest FROM gas_release_generations WHERE release_id=?", (path,))
                ]
                if not generations or any(found != digest for found in generations):
                    return False
        db.execute("INSERT INTO gas_releases VALUES (?,?)", (path, digest))
        return True


def active_gas_release(project, label):
    """Return (folder, expected digest) from the active pointer, not a verified release.

    The shared verification in spsheet_get.gas checks the independent receipt,
    ledger and files. Keep a missing or inconsistent receipt distinct from a
    genuinely absent pointer.

    Read-only: an unregistered project or a missing registry simply has no active
    release (None); nothing is created.
    """
    try:
        identity = gas_project_id(project, create=False)
    except ValueError:
        return None
    row = _readonly_row(
        "gas_active_releases",
        "SELECT g.path,g.digest,g.state,a.release_id FROM gas_active_releases a "
        "LEFT JOIN gas_release_generations g USING(project,label,release_id) "
        "WHERE a.project=? AND a.label=?",
        (identity, label),
    )
    if not row:
        return None
    if row[2] != "PUBLISHED" or Path(row[0]).name != row[3]:
        raise ValueError("共有したGASと共有記録が一致しません．")
    return projects.direct(projects.project(project.name) / row[0]), row[1]
