"""Keep personal saves outside the workspace and attest each deliberate release."""
from contextlib import closing
import hashlib
import base64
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


def _identity(path, book):
    return os.path.normcase(str(path.absolute())), book


PROJECT_ID_FILE = ".spsheet-project-id"


def _pseudonym_identity(db, project):
    """A stable, non-secret project ID kept inside the project folder, so renaming or moving the
    folder keeps the same key. Registry rows keyed by the old absolute path are adopted once."""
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
        legacy = os.path.normcase(str(root.absolute()))
        with db:
            for table in ("project_keys", "name_index"):
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    db.execute(f"UPDATE {table} SET project=? WHERE project=?", (identity, legacy))
    return identity


def _pseudonym_identity_readonly(project):
    """The existing project identity without writing the marker or adopting legacy rows.

    Falls back to the legacy absolute-path key when no marker exists yet, so a project
    registered before the marker file was introduced still resolves read-only."""
    root = projects.project(project.name)
    marker = projects.direct(root / PROJECT_ID_FILE)
    if marker.exists():
        if marker.stat().st_nlink != 1:
            raise ValueError("仮名生成情報にハードリンクは使えません．")
        identity = marker.read_text(encoding="ascii").strip()
        if not identity.startswith("project-") or not identity[8:].isalnum():
            raise ValueError("仮名生成情報のIDファイル形式が正しくありません．")
        return identity
    legacy = os.path.normcase(str(root.absolute()))
    try:
        with _registry_readonly() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_keys'").fetchone() \
                    and db.execute("SELECT 1 FROM project_keys WHERE project=?", (legacy,)).fetchone():
                return legacy
    except (OSError, ValueError, sqlite3.Error):
        pass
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
                if not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_keys'").fetchone():
                    raise ValueError("仮名生成情報がありません．")
                row = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
                if row is None:
                    raise ValueError("仮名生成情報がありません．")
                names = Pseudonyms(row[0])
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='name_index'").fetchone():
                    names.index = {slot: json.loads(entries) for slot, entries in db.execute(
                        "SELECT slot, entries FROM name_index WHERE project=?", (identity,))}
        except sqlite3.Error:
            raise ValueError("仮名生成情報がありません．") from None
        return names

    with _registry() as db:
        identity = _pseudonym_identity(db, project)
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
    with _registry() as db, db:
        identity = _pseudonym_identity(db, project)
        db.executemany("INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                       ((identity, slot, json.dumps(names.index[slot])) for slot in names.updated))


def export_project_pseudonyms(project):
    """Export only the secret key and hashed lookup index needed to reproduce labels."""
    with _registry() as db:
        identity = _pseudonym_identity(db, project)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_keys'").fetchone():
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
        db.execute("CREATE TABLE IF NOT EXISTS project_keys (project TEXT PRIMARY KEY, key BLOB NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS name_index (project TEXT, slot TEXT, entries TEXT, PRIMARY KEY(project, slot))")
        existing = db.execute("SELECT key FROM project_keys WHERE project=?", (identity,)).fetchone()
        if existing and existing[0] != key:
            raise ValueError("この案件には別の仮名生成情報があり，上書きできません．")
        if not existing:
            db.execute("INSERT INTO project_keys VALUES (?,?)", (identity, key))
        # The same key again: merge the lookup index, refusing any entry that disagrees.
        current = {slot: json.loads(entries) for slot, entries in db.execute(
            "SELECT slot, entries FROM name_index WHERE project=?", (identity,))}
        for slot, entries in index.items():
            merged = dict(current.get(slot, {}))
            if any(digest in merged and merged[digest] != label for digest, label in entries.items()):
                raise ValueError("取り込むファイルとこの案件で，仮名の対応が一致しません．")
            merged.update(entries)
            db.execute("INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                       (identity, slot, json.dumps(merged, ensure_ascii=False)))



def gas_project_id(project, *, create=True):
    root = projects.project(project.name)
    if not project.samefile(root):
        raise ValueError("案件フォルダが一致しません．")
    path = os.path.normcase(str(root.resolve(strict=True)))
    if not create:
        try:
            with _registry_readonly() as db:
                if not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gas_projects'").fetchone():
                    raise ValueError("案件のGAS登録がありません．")
                row = db.execute("SELECT id FROM gas_projects WHERE path=?", (path,)).fetchone()
        except sqlite3.Error:
            raise ValueError("案件のGAS登録がありません．") from None
        if not row:
            raise ValueError("案件のGAS登録がありません．")
        return projects.component(row[0])
    with _registry() as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS gas_projects (path TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL)")
        db.execute("INSERT OR IGNORE INTO gas_projects VALUES (?,?)", (path, "project-" + secrets.token_hex(16)))
        return projects.component(db.execute("SELECT id FROM gas_projects WHERE path=?", (path,)).fetchone()[0])


def gas_source_id(project, sid, folder, *, register=True):
    project_id = gas_project_id(project, create=register)
    path = os.path.normcase(str(projects.direct(folder).resolve(strict=True)))
    # Each named standalone folder is its own source; the unnamed one keeps the original empty key.
    if not sid and folder.name != "独立型スクリプト":
        sid = folder.name
    if not register:
        try:
            with _registry_readonly() as db:
                if not db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='gas_sources'").fetchone():
                    raise ValueError("GAS原本の登録がありません．")
                row = db.execute("SELECT id FROM gas_sources WHERE project=? AND book=? AND path=?",
                                 (project_id, sid or "", path)).fetchone()
        except sqlite3.Error:
            raise ValueError("GAS原本の登録がありません．") from None
        if not row:
            raise ValueError("GAS原本の登録先と一致しません．")
        return row[0]
    with _registry() as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS gas_sources (
            project TEXT, book TEXT, path TEXT UNIQUE NOT NULL, id TEXT UNIQUE NOT NULL,
            PRIMARY KEY(project,book))""")
        db.execute("INSERT OR IGNORE INTO gas_sources VALUES (?,?,?,?)",
                   (project_id, sid or "", path, "source-" + secrets.token_hex(16)))
        row = db.execute("SELECT id FROM gas_sources WHERE project=? AND book=? AND path=?",
                         (project_id, sid or "", path)).fetchone()
        if not row:
            raise ValueError("GAS原本の登録先と一致しません．")
        return row[0]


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


def gas_release(project, label, release_id, folder, digest, state, *, expected=None, activate=False):
    """Persist an immutable GAS generation and optionally make a PUBLISHED one current."""
    if (expected, state, activate) not in {
            (None, "READY", False), ("READY", "VISIBLE_UNCONFIRMED", False),
            ("VISIBLE_UNCONFIRMED", "PUBLISHED", True)}:
        raise ValueError("GASの共有状態を指定の状態に変更できません．")
    identity = gas_project_id(project)
    folder = projects.direct(Path(folder))
    target = projects.project(project.name) / "sources" / projects.component(label) / "releases" / projects.component(release_id)
    if folder.absolute() != target.absolute():
        raise ValueError("GASの共有先が一致しません．")
    path = os.path.normcase(str(folder.absolute()))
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
                unresolved = db.execute("SELECT path,state FROM gas_release_generations "
                                        "WHERE project=? AND label=? AND state!='PUBLISHED'", (identity, label))
                if any(previous != "READY" or os.path.lexists(location) for location, previous in unresolved):
                    raise ValueError("共有の結果が不明な版があります．管理者に照合を依頼してください．")
                db.execute("INSERT INTO gas_release_generations VALUES (?,?,?,?,?,?)",
                           (identity, label, release_id, path, digest, state))
            else:
                changed = db.execute("UPDATE gas_release_generations SET state=? WHERE project=? AND label=? "
                                     "AND release_id=? AND state=? AND path=? AND digest=?",
                                     (state, identity, label, release_id, expected, path, digest)).rowcount
                if changed != 1:
                    raise ValueError("GASの共有状態が変わりました．")
            if activate:
                if state != "PUBLISHED":
                    raise ValueError("共有を確定する前の版は有効化できません．")
                db.execute("INSERT INTO gas_active_releases VALUES (?,?,?) ON CONFLICT(project,label) "
                           "DO UPDATE SET release_id=excluded.release_id", (identity, label, release_id))


def active_gas_release(project, label):
    """Return (folder, expected digest) from the active pointer, not a verified release.

    gas.verified_contents checks the independent receipt, ledger and files. Keep a
    missing or inconsistent receipt distinct from a genuinely absent pointer.
    """
    identity = gas_project_id(project)
    with _registry() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gas_active_releases'").fetchone():
            return None
        row = db.execute("SELECT g.path,g.digest,g.state,a.release_id FROM gas_active_releases a "
                         "LEFT JOIN gas_release_generations g USING(project,label,release_id) "
                         "WHERE a.project=? AND a.label=?", (identity, label)).fetchone()
    if not row:
        return None
    if row[2] != "PUBLISHED" or Path(row[0]).name != row[3]:
        raise ValueError("共有したGASと共有記録が一致しません．")
    return projects.direct(Path(row[0])), row[1]


def publish_bytes(path, raw, publisher, *, _state=None):
    """Finish expensive work privately. Link is atomic, same-volume and never overwrites."""
    folder = projects.direct(_home() / "release-staging")
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.stat().st_dev != path.parent.stat().st_dev:
        raise ValueError("共有先と非公開の準備場所は同じボリュームに置いてください．")
    staged = folder / secrets.token_hex(16)
    digest = hashlib.sha256(raw).hexdigest()
    with open(staged, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
        try:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        def expose():
            if _state is not None:
                _state["exposure_started"] = True
            os.link(staged, path)

        if publisher:
            publisher(path, digest, expose)
        else:
            expose()
    finally:
        staged.unlink(missing_ok=True)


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
                    db.execute("DELETE FROM pending_cells WHERE path=?", identity[:1])
                    db.commit()
                raise
            db.execute("INSERT INTO releases VALUES (?,?,?)", (*identity, digest))
            db.execute("DELETE FROM pending_cells WHERE path=?", identity[:1])
            db.commit()
        except BaseException:
            db.rollback()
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


def verify_shared(project, name, book, *, kind="cells", store=None):
    """Independently verify one published cells/header file from local public evidence only."""
    from spsheet_core import outcome
    from . import structure

    path = shared_path(project, name)
    if kind == "header" and not outcome.HEADER_NAME.fullmatch(path.name):
        raise ValueError("見出しの共有ファイル名が形式に一致しません．")
    raw = read_shared(path, book)
    digest = hashlib.sha256(raw).hexdigest()
    doc = structure.parse_reviewed_cells_document(raw, book)
    try:
        with access.read_history(store) as db:
            rows = db.execute(
                "SELECT state, digest, scope FROM publication_intents WHERE project_id=? AND locator=?",
                (gas_project_id(project), f"shared/{path.name}"),
            ).fetchall()
    except sqlite3.Error:
        raise ValueError("共有履歴を照合できません．") from None
    if (len(rows) != 1 or rows[0][:2] != ("CONFIRMED", digest)
            or rows[0][2] not in ((kind,) if kind else ("cells", "header"))):
        raise ValueError("履歴DBの共有の証跡と一致しません．")
    return path, digest, doc
