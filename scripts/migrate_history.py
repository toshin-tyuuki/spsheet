"""人が運用停止中に一度だけ実行する履歴DBとGAS登録記録の一発移行．

v5・v6・v7・v8のどの版の履歴DBからでも現行形式へ移す．送信前の観測値を
保持する write_attempt_pre_values 表を新設する（旧試行には観測値がないため，
結果不明の照合は従来の2値比較へ落とす）．旧形式の開示設定は
実効値のまま明示値へ固定し（旧「渡せる範囲の上限」の表と登録行専用の
タブ名設定は捨てる．タブ名は移行後に構造の自動承認に従う），
旧GAS共有記録は無効化して再共有を要する状態にし，
旧絶対パスで登録された仮名の鍵と索引は案件IDへ移す．旧絶対パス鍵の
セル共有記録（releases・pending_cells）も案件IDと案件からの相対位置
（shared/<ファイル名>）へ読み替える．
GASの配置フォルダ（原本の置き場所・候補・保管用複製を含む非公開領域）は旧鍵の
フォルダから案件IDのフォルダへ実際に移動し，GASの登録記録と共有履歴の案件鍵を
案件IDへ読み替える．共有した版の記録は絶対パスでなく案件フォルダからの相対位置
と版識別子で引く形へ直す．移動先が既にある場合，配置フォルダにリンクやハード
リンクがある場合，記録との対応が取れない場合は，元の状態を変えずに止まる．
旧追記キーは，単一操作の試行だけ正規キーと一致することを証明できるため
そのまま v3 へ移し，証明できない適用済みの追記があるブックは追記を
自動承認から確認必須へ締めて移す．
未解決の旧追記試行や競合など変換できない記録があれば，元のDBを変えずに止まる．
再実行しても安全である（移行済みのDBでは何も変えない）．
"""

import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from spsheet_core import access, projects, require_person

POST_V5_TABLES = frozenset(
    {
        "write_vetoes",
        "write_veto_members",
        "write_veto_labels",
        "write_attempt_pre_values",
        "attempt_proposals",
        "write_attempt_undo_snapshots",
    }
)
MIGRATED_MARKER = access.MIGRATED_MARKER
PROJECT_ID_FILE = ".spsheet-project-id"
_READ_LABELS = frozenset(access.Store.READ_VETOES.values())
_PROJECT_ID = re.compile(r"project-[0-9A-Za-z]+")
_AUTO_INDEPENDENT_PREFIX = "auto_full_independent:"


class PartialMigrationError(RuntimeError):
    """The history DB committed but releases.sqlite did not; a re-run finishes it."""


def check(db):
    if (
        db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise ValueError("履歴DBの整合性を確認できません．")


def tables(db):
    return {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def _columns(db, name):
    return db.execute(f'PRAGMA table_info("{name}")').fetchall()


def validate_v5(old, template):
    template_tables = tables(template)
    if not POST_V5_TABLES <= template_tables:
        raise ValueError("現行の履歴DBテンプレートの構成を確認できません．")
    v5_shared = template_tables - POST_V5_TABLES
    expected = v5_shared | {"legacy_job_aliases"}
    actual = tables(old)
    # The dropped legacy ceiling table may still be present; migration discards it.
    if (
        actual - {"disclosures"} not in (expected, expected - {"retry_attempts"})
        or old.execute("""
        SELECT 1 FROM sqlite_schema WHERE type='view'
            OR (type='trigger' AND name NOT GLOB 'guard_v4_*')
    """).fetchone()
    ):
        raise ValueError("v0.5.1の履歴DBとテーブル構成が異なります．")
    for name in v5_shared & actual:
        if _columns(old, name) != _columns(template, name):
            raise ValueError(f"{name} の列定義が異なります．")
    check(old)
    if old.execute("SELECT id FROM policy_global").fetchall() != [(1,)]:
        raise ValueError("許可設定の版を確認できません．")


_REQUIRED_TABLES = {
    "rules",
    "managed",
    "jobs",
    "reservations",
    "headers",
    "appends",
    "settings",
    "books",
    "disclosure_prefs",
    "policy_rev",
    "policy_global",
    "attempts",
    "reservation_owners",
    "append_reservations",
    "gas_candidate_intents",
    "append_attempts",
    "new_append_authorizations",
    "publication_intents",
    "attempt_reasons",
    "attempt_stages",
}


def validate_v6_v7(db, version, template=None):
    if not _REQUIRED_TABLES <= tables(db):
        raise ValueError("履歴DBのテーブル構成が異なります．")
    if template is not None:
        # These paths only advance the version (no rebuild), so the core
        # tables must already match the current template column for column,
        # at the same level validate_v5 checks. The v6/v7/v8 schemas in the
        # git tags define these tables identically, so a legitimate
        # database of any of those versions passes.
        for name in sorted(_REQUIRED_TABLES):
            if _columns(db, name) != _columns(template, name):
                raise ValueError(f"{name} の列定義が異なります．")
    check(db)
    if db.execute("SELECT id FROM policy_global").fetchall() != [(1,)]:
        raise ValueError("許可設定の版を確認できません．")


def _unresolved_v2_attempts(db):
    """Attempts still linked to an append:v2 key whose outcome is not settled."""
    linked = set()
    for sql in (
        "SELECT owner_attempt FROM append_reservations WHERE semantic_key GLOB 'append:v2:*'",
        "SELECT attempt_id FROM append_attempts WHERE semantic_key GLOB 'append:v2:*'",
        "SELECT prior_attempt_id FROM new_append_authorizations WHERE semantic_key GLOB 'append:v2:*'",
        "SELECT consumed_attempt_id FROM new_append_authorizations WHERE semantic_key GLOB 'append:v2:*'",
    ):
        linked.update(row[0] for row in db.execute(sql))
    unresolved = []
    for attempt_id in sorted(linked):
        row = db.execute("SELECT state,effect FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            unresolved.append(attempt_id)
        elif row[0] in access.ATTEMPT_HISTORY["unresolved"] or row[1] in ("unknown", "possibly_visible"):
            unresolved.append(attempt_id)
    return unresolved


def validate_semantics(db, version):
    """Refuse anything the one-shot conversion cannot carry over safely."""
    for table in ("append_reservations", "append_attempts", "new_append_authorizations"):
        if db.execute(f"""
            SELECT 1 FROM {table} WHERE semantic_key NOT GLOB 'append:v[23]:*'
        """).fetchone():
            raise ValueError(f"{table} に未知形式の追記キーがあります．旧環境で照合してください．")
    if _unresolved_v2_attempts(db):
        raise ValueError(
            "旧形式の追記（append:v2）の未解決の試行があります．履歴と各タブの末尾を照合してから移行してください．"
        )
    # Converted v2 keys must not collide with an existing v3 key.
    if db.execute("""
        SELECT 1 FROM append_reservations r JOIN append_reservations v
            ON v.semantic_key='append:v3:' || substr(r.semantic_key, 11)
            WHERE r.semantic_key GLOB 'append:v2:*'
    """).fetchone():
        raise ValueError("旧形式と新形式の追記キーが衝突します．旧環境で照合してください．")
    if db.execute("""
        SELECT 1 FROM append_attempts r JOIN append_attempts v
            ON v.attempt_id=r.attempt_id
            AND v.semantic_key='append:v3:' || substr(r.semantic_key, 11)
            WHERE r.semantic_key GLOB 'append:v2:*'
    """).fetchone():
        raise ValueError("旧形式と新形式の追記キーが衝突します．旧環境で照合してください．")
    if version == 5:
        if db.execute("SELECT 1 FROM legacy_job_aliases").fetchone():
            raise ValueError("旧形式の記録だけが残る履歴があります．旧環境で照合してください．")
        if db.execute("""
            SELECT 1 FROM append_reservations r LEFT JOIN attempts a
                ON a.attempt_id=r.owner_attempt AND a.book=r.book
                WHERE a.attempt_id IS NULL
            UNION ALL SELECT 1 FROM reservations r LEFT JOIN reservation_owners o USING(digest)
                LEFT JOIN attempts a ON a.attempt_id=o.owner_attempt WHERE a.attempt_id IS NULL
            UNION ALL SELECT 1 FROM jobs j LEFT JOIN reservation_owners o USING(digest)
                WHERE j.digest NOT GLOB 'read-*' AND j.digest NOT GLOB 'att-*' AND o.digest IS NULL
            LIMIT 1
        """).fetchone():
            raise ValueError("持ち主を特定できない旧形式の記録があります．旧環境で照合してください．")


def _is_legacy_sheets_veto(digest, label):
    """Mirror of ``access._is_legacy_veto``: a memberless pre-members Sheets fingerprint."""
    if not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
        return False
    if label in _READ_LABELS:
        return False
    if label:
        head, sep, rest = label.partition("：")
        if head == "GAS" and sep and "." in rest and "：" not in rest:
            return False
    return True


def _legacy_veto_rows(db):
    """Memberless vetoes the old body treated as Sheets fingerprints (now re-review)."""
    if not {"write_vetoes", "write_veto_members", "write_veto_labels"} <= tables(db):
        return []
    rows = db.execute(
        "SELECT v.book,v.digest,l.summary FROM write_vetoes v "
        "LEFT JOIN write_veto_labels l ON l.book=v.book AND l.digest=v.digest "
        "WHERE NOT EXISTS (SELECT 1 FROM write_veto_members m WHERE m.book=v.book AND m.digest=v.digest)"
    ).fetchall()
    return [(book, digest) for book, digest, label in rows if _is_legacy_sheets_veto(digest, label)]


def _legacy_append_classification(db):
    """Split legacy append:v2 keys into provably canonical keys and risky books.

    A v2 key is the digest of the append rows in proposal order, while v3 sorts
    the rows by tab ID (stable within a tab). The stored rows themselves are
    gone -- the DB keeps only the digest, the book, the selected operation IDs
    and the attempt counts -- so the canonical digest cannot be recomputed in
    general. One case is provable from what remains: an attempt that submitted
    exactly one operation recorded a single append operation on a single tab,
    so sorting by tab ID cannot reorder its rows and the v2 digest already is
    the canonical digest. Every other key keeps its digest under the v3 prefix
    for history, but if such a key was applied, its book is returned so the
    caller can stop automatic appends there (see _apply_semantics).
    """
    linked = {}

    def note(key, attempt_ids=(), book=None, single=False):
        entry = linked.setdefault(key, {"attempts": set(), "books": set(), "single": False})
        entry["attempts"].update(attempt_id for attempt_id in attempt_ids if attempt_id)
        if book:
            entry["books"].add(book)
        entry["single"] = entry["single"] or single

    for key, attempt_id, book in db.execute(
        "SELECT semantic_key,attempt_id,book FROM append_attempts WHERE semantic_key GLOB 'append:v2:*'"
    ):
        note(key, (attempt_id,), book)
    for key, owner, book, selected in db.execute(
        "SELECT semantic_key,owner_attempt,book,selected_op_ids FROM append_reservations "
        "WHERE semantic_key GLOB 'append:v2:*'"
    ):
        try:
            single = len(json.loads(selected)) == 1
        except TypeError, ValueError:
            single = False
        note(key, (owner,), book, single)
    for key, prior, consumed, book in db.execute(
        "SELECT semantic_key,prior_attempt_id,consumed_attempt_id,book "
        "FROM new_append_authorizations WHERE semantic_key GLOB 'append:v2:*'"
    ):
        note(key, (prior, consumed), book)
    attempts = {}
    if linked:
        ids = sorted({attempt_id for entry in linked.values() for attempt_id in entry["attempts"]})
        slots = ",".join("?" for _ in ids)
        for attempt_id, selected_count, state, effect, book in db.execute(
            f"SELECT attempt_id,selected_count,state,effect,book FROM attempts WHERE attempt_id IN ({slots})", ids
        ):
            attempts[attempt_id] = (selected_count, state, effect, book)
    provable, review_books = set(), set()
    for key, entry in linked.items():
        if entry["single"] or any(attempts.get(attempt_id, (None,))[0] == 1 for attempt_id in entry["attempts"]):
            provable.add(key)
            continue
        for attempt_id in entry["attempts"]:
            row = attempts.get(attempt_id)
            if row is not None and row[1] == "APPLIED" and row[2] == "applied":
                review_books.update(book for book in (row[3], *entry["books"]) if book)
    return provable, review_books


def _disclosure_state(db):
    """Legacy (ceiling, preference, independence) values as stored."""
    present = tables(db)
    ceilings = dict(db.execute("SELECT book,level FROM disclosures")) if "disclosures" in present else {}
    prefs = dict(db.execute("SELECT book,auto_level FROM disclosure_prefs")) if "disclosure_prefs" in present else {}
    independent = (
        {
            name[len(_AUTO_INDEPENDENT_PREFIX) :]
            for (name,) in db.execute("SELECT name FROM settings WHERE name GLOB 'auto_full_independent:*'")
        }
        if "settings" in present
        else set()
    )
    return ceilings, prefs, independent


def _apply_semantics(db, state=None):
    """Materialize legacy effective disclosure values, drop the ceiling table, convert append keys."""
    if state is None:
        state = _disclosure_state(db)
    ceilings, prefs, independent = state
    for book in set(ceilings) | set(prefs):
        effective = (
            "full"
            if prefs.get(book) == "full" and (ceilings.get(book, "limited") == "full" or book in independent)
            else "limited"
        )
        db.execute("INSERT OR REPLACE INTO disclosure_prefs VALUES(?,?)", (book, effective))
        if effective != prefs.get(book):
            # The stored permission-relevant value actually changed (the
            # normal update path bumps the revision on exactly this
            # before/after difference); unchanged books keep their revision.
            db.execute("INSERT INTO policy_rev VALUES(?,1) ON CONFLICT(book) DO UPDATE SET rev=rev+1", (book,))
    db.execute("DELETE FROM settings WHERE name GLOB 'auto_full_independent:*'")
    # The dedicated registered-range tab-name choice is gone: ranges now follow
    # the structure auto approval, so the stored rows are discarded (a range
    # that showed the real name may return to a pseudonym after migration).
    db.execute("DELETE FROM settings WHERE name GLOB 'header_tab_names:*'")
    _provable, review_books = _legacy_append_classification(db)
    for table in ("append_reservations", "append_attempts", "new_append_authorizations"):
        db.execute(
            f"UPDATE {table} SET semantic_key='append:v3:' || substr(semantic_key, 11) "
            "WHERE semantic_key GLOB 'append:v2:*'"
        )
    # Keys that cannot be proved canonical may miss a regenerated identical
    # append, so books with an applied one keep the digest for history but lose
    # automatic appends: the append rule is tightened to manual confirmation
    # (never loosened, and reversible in the management screen after the tail
    # of each tab has been checked). Books already at confirmation or refusal,
    # and books whose only unprovable keys were never applied, are untouched.
    for book in sorted(review_books):
        row = db.execute("SELECT mode FROM rules WHERE book=? AND action='append'", (book,)).fetchone()
        if row is not None and row[0] == "許可":
            db.execute("UPDATE rules SET mode='確認',expires=0 WHERE book=? AND action='append'", (book,))
            db.execute("INSERT INTO policy_rev VALUES(?,1) ON CONFLICT(book) DO UPDATE SET rev=rev+1", (book,))
    for book, digest in _legacy_veto_rows(db):
        for table in ("write_veto_members", "write_veto_labels", "write_vetoes"):
            db.execute(f"DELETE FROM {table} WHERE book=? AND digest=?", (book, digest))
    db.execute("DELETE FROM settings WHERE name='v4_write_guard'")
    db.execute("DROP TABLE IF EXISTS disclosures")
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,1)", (MIGRATED_MARKER,))


def _ensure_pre_send_table(db):
    """Add the v8 pre-send evidence table if an older DB does not have it yet."""
    for sql in access.Store.AUXILIARY_DDL:
        if sql.startswith("CREATE TABLE write_attempt_pre_values"):
            db.execute(sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
            return
    raise ValueError("現行形式の送信前観測値の表を確認できません．")


def _migrated(db):
    return (
        bool(db.execute("SELECT 1 FROM settings WHERE name=? AND value=1", (MIGRATED_MARKER,)).fetchone())
        if "settings" in tables(db)
        else False
    )


def rebuild(db, backup, template):
    # Rebuild under the original SQLite write lock. No file swap or stale WAL.
    original = tables(backup)
    for name in original:
        db.execute(f'DROP TABLE "{name}"')
    for (sql,) in template.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid"):
        db.execute(sql)
    for name in tables(template) & original:
        rows = backup.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
        marks = ",".join("?" for _ in rows.description)
        copied = db.executemany(f'INSERT INTO "{name}" VALUES ({marks})', rows).rowcount
        if copied != backup.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]:
            raise ValueError(f"{name} の移行件数が一致しません．")
    check(db)


def _valid_gas_record(text):
    try:
        record = json.loads(text)
    except TypeError, ValueError:
        return False
    return (
        isinstance(record, dict)
        and set(record) == {"files", "revealed_books"}
        and isinstance(record["files"], dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in record["files"].items())
        and isinstance(record["revealed_books"], list)
        and all(isinstance(b, str) and b for b in record["revealed_books"])
        and len(set(record["revealed_books"])) == len(record["revealed_books"])
    )


def _marker_identity(root):
    """(identity, needs_new_marker) for a legacy absolute-path key, or stop."""
    if root.is_symlink() or root.is_junction():
        raise ValueError("旧形式の仮名記録の案件フォルダがリンクになっています．")
    marker = root / PROJECT_ID_FILE
    if marker.exists() or marker.is_symlink():
        if marker.is_symlink() or marker.is_junction() or marker.stat().st_nlink != 1:
            raise ValueError("仮名生成情報にハードリンクやリンクは使えません．")
        identity = marker.read_text(encoding="ascii").strip()
        if not _PROJECT_ID.fullmatch(identity):
            raise ValueError("仮名生成情報のIDファイル形式が正しくありません．")
        return identity, False
    if not root.is_dir():
        raise ValueError("旧絶対パスで登録された仮名記録の案件フォルダが見つかりません．移行を止めます．")
    return "project-" + secrets.token_hex(16), True


def _is_link_path(path):
    return path.is_symlink() or path.is_junction()


def _validate_drop_tree(root):
    """Refuse a private GAS tree migration cannot carry over safely (still no writes)."""
    if _is_link_path(root) or not root.is_dir():
        raise ValueError("移動するGASの配置フォルダを確認できません．移行を止めます．")
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        for name in dirnames:
            if _is_link_path(current / name):
                raise ValueError("GASの配置フォルダにリンクが含まれています．移行を止めます．")
        for name in filenames:
            entry = current / name
            if _is_link_path(entry) or entry.stat().st_nlink != 1:
                raise ValueError("GASの配置フォルダにリンクやハードリンクが含まれています．移行を止めます．")
    # Bound folders are identified by spreadsheet.json; two folders claiming
    # the same spreadsheet cannot be told apart after the move.
    claimed = set()
    for child in root.iterdir():
        record = child / "spreadsheet.json"
        if not child.is_dir() or _is_link_path(record) or not record.is_file():
            continue
        try:
            sid = json.loads(record.read_text(encoding="utf-8")).get("spreadsheet_id")
        except OSError, ValueError, AttributeError:
            continue
        if isinstance(sid, str) and sid:
            if sid in claimed:
                raise ValueError("同じスプレッドシートの配置フォルダが複数あります．移行を止めます．")
            claimed.add(sid)


def _plan_cells(db, present, plan, identity_for):
    """Plan re-keying old absolute-path cell receipts to (project ID, shared/<name>).

    A row whose project folder cannot be identified from its recorded path,
    or two rows that would land on the same new key with different contents,
    stop the migration before anything is written.
    """
    shapes = (
        ("releases", ["path", "book", "digest"], ["project", "path", "book", "digest"]),
        ("pending_cells", ["path"], ["project", "path"]),
    )

    def locator_for(path_text):
        path = Path(path_text or "")
        if not path.is_absolute() or path.parent.name != "shared" or not path.name:
            raise ValueError("旧絶対パスで登録されたセル共有記録の位置を特定できません．移行を止めます．")
        root = path.parent.parent
        if _is_link_path(root):
            raise ValueError("旧絶対パスで登録されたセル共有記録の案件フォルダがリンクになっています．移行を止めます．")
        if root.exists():
            root = root.resolve()
        return identity_for(root), f"shared/{path.name}"

    for name, old_columns, new_columns in shapes:
        if name not in present:
            continue
        columns = [row[1] for row in _columns(db, name)]
        if columns == new_columns:
            continue
        if columns != old_columns:
            raise ValueError(f"{name} の列定義が未知の形式です．移行を止めます．")
        moves = plan["cell_release_moves"] if name == "releases" else plan["cell_pending_moves"]
        plan["rebuild_releases" if name == "releases" else "rebuild_pending"] = True
        seen = {}
        rows = db.execute(f"SELECT * FROM {name}").fetchall()
        for row in rows:
            identity, locator = locator_for(row[0])
            converted = (identity, locator, *row[1:])
            key = (identity, locator)
            if key in seen:
                if seen[key] != converted[2:]:
                    raise ValueError("旧絶対パスのセル共有記録が衝突します．移行を止めます．")
                continue
            seen[key] = converted[2:]
            moves.append(converted)


def _plan_releases(db, sources_dir=None):
    """Validate releases.sqlite and return the conversion plan (no writes yet)."""
    present = tables(db)
    for name, columns in (
        ("gas_originals", ("path", "files")),
        ("project_keys", ("project", "key")),
        ("name_index", ("project", "slot", "entries")),
        ("gas_projects", ("path", "id")),
        ("gas_sources", ("project", "book", "path", "id")),
        ("gas_releases", ("path", "digest")),
        ("gas_release_generations", ("project", "label", "release_id", "path", "digest", "state")),
        ("gas_active_releases", ("project", "label", "release_id")),
    ):
        if name in present and [row[1] for row in _columns(db, name)] != list(columns):
            raise ValueError(f"{name} の列定義が未知の形式です．")
    check(db)
    plan = {
        "drop_gas": [],
        "markers": [],
        "key_moves": [],
        "drop_keys": [],
        "index_merges": {},
        "has_index": "name_index" in present,
        "gas_map": {},
        "gas_moves": [],
        "gas_source_paths": [],
        "gas_generation_paths": [],
        "gas_receipt_keys": [],
        "cell_release_moves": [],
        "cell_pending_moves": [],
        "rebuild_releases": False,
        "rebuild_pending": False,
        "drop_gas_projects": False,
        "known_gas_ids": set(),
    }
    identities = {}

    def identity_for(root):
        # One marker identity per project root, shared by the pseudonym, GAS
        # and cell-release conversions (a fresh marker is planned once,
        # created in _apply_releases). The same folder recorded under
        # differently spelled absolute paths must share one identity.
        key = os.path.normcase(str(root.resolve())) if root.exists() else os.path.normcase(str(root))
        if key not in identities:
            identity, fresh = _marker_identity(root)
            identities[key] = identity
            plan["known_gas_ids"].add(identity)
            if fresh:
                plan["markers"].append((root / PROJECT_ID_FILE, identity))
        return identities[key]

    if "gas_originals" in present:
        for path, text in db.execute("SELECT path,files FROM gas_originals"):
            if not _valid_gas_record(text):
                plan["drop_gas"].append(path)
    keys = dict(db.execute("SELECT project,key FROM project_keys")) if "project_keys" in present else {}
    index = {}
    if "name_index" in present:
        for project, slot, entries in db.execute("SELECT project,slot,entries FROM name_index"):
            index.setdefault(project, {})[slot] = json.loads(entries)
    # Several legacy spellings can name one folder (and one marker identity):
    # accumulate the surviving key and the merged index per identity across
    # the whole loop, or later spellings would overwrite earlier merges and
    # orphan their index rows. The first legacy key moves; same-key repeats
    # are dropped, and any genuinely different key stops the migration --
    # either key may already have produced shared documents, so a person
    # picks the side to keep (see the collision message) and re-runs.
    planned_keys = {}
    merged_indexes = {}
    legacies_by_identity = {}
    for legacy in sorted(p for p in keys if not _PROJECT_ID.fullmatch(p or "")):
        root = Path(legacy or "")
        if not root.is_absolute():
            raise ValueError("旧絶対パスで登録された仮名記録の案件フォルダを特定できません．移行を止めます．")
        identity = identity_for(root)
        if identity == legacy:
            continue
        existing = planned_keys.get(identity, keys.get(identity))
        if existing is not None:
            if existing != keys[legacy]:
                raise ValueError(
                    "旧絶対パスの仮名鍵と案件IDの仮名鍵が衝突します．"
                    "すべての処理を停止し，releases.sqlite を保全したうえで，残したい鍵の project_keys 行だけを残し，"
                    "もう一方の project_keys 行とその name_index 行を削除してから，再実行してください．"
                    "削除した鍵で共有した文書は再共有が必要です．移行を止めます．"
                )
            plan["drop_keys"].append(legacy)
        else:
            plan["key_moves"].append((legacy, identity))
            planned_keys[identity] = keys[legacy]
        merged = merged_indexes.get(identity)
        if merged is None:
            merged = {slot: dict(entries) for slot, entries in index.get(identity, {}).items()}
            merged_indexes[identity] = merged
        for slot, entries in index.get(legacy, {}).items():
            current = merged.get(slot, {})
            if any(d in current and current[d] != label for d, label in entries.items()):
                raise ValueError("旧絶対パスの仮名索引が案件IDの索引と衝突します．移行を止めます．")
            merged[slot] = {**current, **entries}
        legacies_by_identity.setdefault(identity, []).append(legacy)
    for identity, merged in merged_indexes.items():
        plan["index_merges"][identity] = (tuple(legacies_by_identity[identity]), merged)
    _plan_cells(db, present, plan, identity_for)
    _plan_gas(db, present, plan, identity_for, sources_dir)
    return plan


def _plan_gas(db, present, plan, identity_for, sources_dir):
    """Plan the GAS drop-folder move and record re-keying (still no writes)."""
    sources = {
        name: db.execute(f"SELECT * FROM {name}").fetchall()
        for name in ("gas_sources", "gas_release_generations", "gas_active_releases")
        if name in present
    }
    if "gas_projects" in present:
        plan["drop_gas_projects"] = True
        if sources_dir is not None and (_is_link_path(sources_dir) or sources_dir.is_file()):
            raise ValueError("GASの配置フォルダの親がリンクになっています．移行を止めます．")
        for path, old_id in db.execute("SELECT path,id FROM gas_projects"):
            if not isinstance(old_id, str) or not _PROJECT_ID.fullmatch(old_id):
                raise ValueError("旧形式のGAS登録の識別子を確認できません．移行を止めます．")
            root = Path(path or "")
            if not root.is_absolute():
                raise ValueError("旧絶対パスで登録されたGAS登録の案件フォルダを特定できません．移行を止めます．")
            identity = identity_for(root)
            if old_id == identity:
                continue
            if old_id in plan["gas_map"] or identity in plan["gas_map"].values():
                raise ValueError("旧形式のGAS登録が衝突します．移行を止めます．")
            plan["gas_map"][old_id] = identity
    known = set(plan["gas_map"].values())
    if "project_keys" in present:
        known.update(
            row[0] for row in db.execute("SELECT project FROM project_keys") if _PROJECT_ID.fullmatch(row[0] or "")
        )
    known.update(plan["known_gas_ids"])
    plan["known_gas_ids"] = known | set(plan["gas_map"])
    if "gas_projects" in present:
        for rows in sources.values():
            for row in rows:
                if row[0] not in plan["known_gas_ids"]:
                    raise ValueError("対応する案件を特定できないGAS登録があります．移行を止めます．")
    if sources_dir is None:
        if plan["gas_map"]:
            raise ValueError("GASの配置フォルダの場所を確認できません．移行を止めます．")
        sources_dir = Path("sources")
    roots = {}
    for old_id, identity in plan["gas_map"].items():
        old_root, new_root = sources_dir / old_id, sources_dir / identity
        roots[old_id] = (old_root, new_root)
        old_there, new_there = os.path.lexists(old_root), os.path.lexists(new_root)
        if old_there and new_there:
            raise ValueError("移動先のGAS配置フォルダが既にあります．移行を止めます．")
        if old_there:
            _validate_drop_tree(old_root)
            plan["gas_moves"].append((old_root, new_root))
        elif new_there:
            # An interrupted earlier run already renamed the folder; the
            # still-uncommitted records are re-keyed below without moving again.
            _validate_drop_tree(new_root)
        elif any(row[0] == old_id for row in sources.get("gas_sources", ())):
            raise ValueError("記録に対応するGASの配置フォルダが見つかりません．移行を止めます．")
    for project, book, path, _source_id in sources.get("gas_sources", ()):
        if project not in plan["gas_map"]:
            continue
        old_root, new_root = roots[project]
        if not Path(path or "").is_absolute():
            raise ValueError("GAS原本の登録パスを確認できません．移行を止めます．")
        old_base = os.path.normcase(str(old_root.absolute()))
        new_base = os.path.normcase(str(new_root.absolute()))
        folded = os.path.normcase(str(path))
        if folded == old_base or folded.startswith(old_base + os.sep):
            new_path = str(new_root.absolute()) + str(path)[len(old_base) :]
        elif folded == new_base or folded.startswith(new_base + os.sep):
            new_path = str(path)
        else:
            raise ValueError("GAS原本の登録が配置フォルダの外を指しています．移行を止めます．")
        existing_root = new_root if os.path.lexists(new_root) else old_root
        if os.path.lexists(existing_root):
            # Strip the separator: joining a rooted remainder on Windows
            # would discard existing_root and miss the bound folder.
            tail = str(path)[len(old_base) :].lstrip("\\/")
            record = Path(new_path) if folded.startswith(new_base) else existing_root / tail
            meta = record / "spreadsheet.json"
            if meta.is_file() and not _is_link_path(meta):
                try:
                    sid = json.loads(meta.read_text(encoding="utf-8")).get("spreadsheet_id")
                except OSError, ValueError, AttributeError:
                    sid = None
                if isinstance(sid, str) and sid and book and book != sid:
                    raise ValueError("GAS原本の登録と配置フォルダの記録が一致しません．移行を止めます．")
        if new_path != str(path):
            plan["gas_source_paths"].append((str(path), new_path))
    for project, label, release_id, path, _digest, _state in sources.get("gas_release_generations", ()):
        parts = Path(path).parts
        if (
            len(parts) < 4
            or parts[-4].casefold() != "sources"
            or parts[-3].casefold() != str(label).casefold()
            or parts[-2].casefold() != "releases"
            or parts[-1].casefold() != str(release_id).casefold()
        ):
            raise ValueError("共有した版の記録パスを確認できません．移行を止めます．")
        relative = "/".join(("sources", str(label), "releases", str(release_id)))
        if str(path) != relative:
            plan["gas_generation_paths"].append((str(path), relative))
    for name in ("gas_release_generations", "gas_active_releases"):
        if name not in sources:
            continue
        seen = {}
        for row in sources[name]:
            project = plan["gas_map"].get(row[0], row[0])
            key = (project, row[1], row[2]) if name == "gas_release_generations" else (project, row[1])
            if key in seen and seen[key] != row:
                raise ValueError("案件IDへ読み替えたGAS登録が衝突します．移行を止めます．")
            seen[key] = row
    dropped = set(plan["drop_gas"])
    for name in ("gas_releases", "gas_originals"):
        if name not in present:
            continue
        claimed = {}
        for path, *_rest in db.execute(f"SELECT path FROM {name}"):
            if name == "gas_originals" and path in dropped:
                continue
            new_key = Path(str(path)).name
            if not new_key or new_key in (".", ".."):
                raise ValueError("共有記録のパスを確認できません．移行を止めます．")
            if claimed.setdefault(new_key, str(path)) != str(path):
                raise ValueError("同じ版識別子の共有記録が複数あります．移行を止めます．")
            if str(path) != new_key:
                plan["gas_receipt_keys"].append((name, str(path), new_key))


def _apply_releases(db, plan):
    if plan.get("rebuild_releases"):
        db.execute("""CREATE TABLE releases_new (
            project TEXT NOT NULL, path TEXT NOT NULL, book TEXT, digest TEXT,
            PRIMARY KEY(project,path))""")
        db.executemany("INSERT INTO releases_new VALUES (?,?,?,?)", plan["cell_release_moves"])
        db.execute("DROP TABLE releases")
        db.execute("ALTER TABLE releases_new RENAME TO releases")
    if plan.get("rebuild_pending"):
        db.execute("""CREATE TABLE pending_cells_new (
            project TEXT NOT NULL, path TEXT NOT NULL, PRIMARY KEY(project,path))""")
        db.executemany("INSERT INTO pending_cells_new VALUES (?,?)", plan["cell_pending_moves"])
        db.execute("DROP TABLE pending_cells")
        db.execute("ALTER TABLE pending_cells_new RENAME TO pending_cells")
    for path in plan["drop_gas"]:
        db.execute("DELETE FROM gas_originals WHERE path=?", (path,))
    for marker, identity in plan["markers"]:
        # Published whole: a half-written marker would be refused by every re-run.
        projects.write_new(marker, (identity + "\n").encode("ascii"))
        plan.setdefault("created_markers", []).append((marker, identity))
    for legacy, identity in plan["key_moves"]:
        db.execute("UPDATE project_keys SET project=? WHERE project=?", (identity, legacy))
    for legacy in plan["drop_keys"]:
        db.execute("DELETE FROM project_keys WHERE project=?", (legacy,))
    if plan["has_index"]:
        for identity, (legacies, merged) in plan["index_merges"].items():
            keys = (identity, *legacies)
            marks = ",".join("?" for _ in keys)
            db.execute(f"DELETE FROM name_index WHERE project IN ({marks})", keys)
            for slot, entries in merged.items():
                db.execute(
                    "INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                    (identity, slot, json.dumps(entries, ensure_ascii=False)),
                )
    for old_path, new_path in plan.get("gas_source_paths", []):
        db.execute("UPDATE gas_sources SET path=? WHERE path=?", (new_path, old_path))
    for name, old_path, new_key in plan.get("gas_receipt_keys", []):
        db.execute(f"UPDATE {name} SET path=? WHERE path=?", (new_key, old_path))
    for old_path, relative in plan.get("gas_generation_paths", []):
        db.execute("UPDATE gas_release_generations SET path=? WHERE path=?", (relative, old_path))
    for old_id, identity in plan.get("gas_map", {}).items():
        for name in ("gas_sources", "gas_release_generations", "gas_active_releases"):
            db.execute(f"UPDATE {name} SET project=? WHERE project=?", (identity, old_id))
    if plan.get("drop_gas_projects"):
        db.execute("DROP TABLE IF EXISTS gas_projects")


def _state(db):
    """Changes whenever a row or the schema changes in this connection."""
    return (
        db.total_changes,
        db.execute("PRAGMA schema_version").fetchone(),
        db.execute("PRAGMA user_version").fetchone(),
    )


def _private_db(folder, name):
    path = folder / name
    if folder.is_symlink() or folder.is_junction() or path.is_symlink():
        raise ValueError(f"移行元の {name} がリンクになっています．")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"移行元の {name} が見つからないか，ハードリンクになっています．")
    return path


def migrate(folder):
    """Migrate history.sqlite (and releases.sqlite if present) under the exclusive lock.

    Returns (history_backup, releases_backup_or_None), or (None, None) without
    leaving a backup when everything was already migrated. On any refusal the
    original databases are unchanged (all work happens in transactions that
    are rolled back, with pre-write validation of every stop condition).
    """
    folder = Path(folder)
    path = _private_db(folder, "history.sqlite")
    if path is None:
        raise ValueError("移行元の history.sqlite が見つかりません．")
    releases_path = _private_db(folder, "releases.sqlite")
    uri = path.absolute().as_uri()
    with (
        access.exclusive(folder),
        closing(access.Store(":memory:").db) as template,
        closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0)) as db,
        db,
    ):
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        (version,) = db.execute("PRAGMA user_version").fetchone()
        if version not in (5, 6, 7, 8) or access.HISTORY_VERSION != 8:
            raise ValueError("対応していない履歴DBの版です．v5・v6・v7・v8以外は移行できません．")
        if version == 5:
            validate_v5(db, template)
        else:
            validate_v6_v7(db, version, template)
        already = _migrated(db)
        if not already:
            validate_semantics(db, version)
        before = _state(db)
        directory = Path(tempfile.mkdtemp(prefix="backup-", dir=folder))
        saved = []
        plan = None
        releases_db = None
        disclosure_state = None
        history_committed = False
        # True once the folder layout no longer matches the uncommitted DB
        # rows (all moves done, or a rename-back failed): created markers
        # must then stay so a re-run resumes under the same identity.
        moves_settled_away = False
        backups_started = False
        try:
            # A second connection reads the committed snapshot while writers are excluded.
            with (
                closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source,
                closing(sqlite3.connect(directory / "incomplete-history.sqlite")) as backup,
            ):
                source.backup(backup)
                if version == 5:
                    validate_v5(backup, template)
                else:
                    validate_v6_v7(backup, version, template)
                if not already:
                    validate_semantics(backup, version)
                backup.execute("PRAGMA query_only=ON")
                if version == 5:
                    # The rebuild discards the legacy ceiling table, so keep its
                    # values from the snapshot for materialization below.
                    disclosure_state = _disclosure_state(backup)
                    rebuild(db, backup, template)
                    db.execute(f"PRAGMA user_version={access.HISTORY_VERSION}")
                elif version == 6:
                    db.execute(f"PRAGMA user_version={access.HISTORY_VERSION}")
            saved.append((directory / "incomplete-history.sqlite", directory / path.name))
            if releases_path is not None:
                ruri = releases_path.absolute().as_uri()
                releases_db = sqlite3.connect(ruri + "?mode=rw", uri=True, timeout=0)
                releases_db.execute("PRAGMA trusted_schema=OFF")
                releases_db.execute("BEGIN IMMEDIATE")
                releases_before = _state(releases_db)
                with (
                    closing(sqlite3.connect(ruri + "?mode=ro", uri=True)) as source,
                    closing(sqlite3.connect(directory / "incomplete-releases.sqlite")) as backup,
                ):
                    source.backup(backup)
                    backup.execute("PRAGMA query_only=ON")
                    plan = _plan_releases(backup, folder / "sources")
                saved.append((directory / "incomplete-releases.sqlite", directory / releases_path.name))
            if not already:
                _apply_semantics(db, disclosure_state)
            else:
                # Semantics were materialized by an earlier run; only the
                # dropped ceiling table and tab-name rows remain to discard.
                # Never recompute from them: the stored values already win.
                if "disclosures" in tables(db):
                    db.execute("DROP TABLE disclosures")
                db.execute("DELETE FROM settings WHERE name GLOB 'header_tab_names:*'")
            if plan is not None:
                # Shared-history rows carry the same project key; an ID with no
                # correspondence in the registry cannot be re-keyed safely.
                if plan.get("drop_gas_projects") and "publication_intents" in tables(db):
                    known = plan.get("known_gas_ids", set())
                    unknown = {
                        row[0] for row in db.execute("SELECT DISTINCT project_id FROM publication_intents")
                    } - known
                    if unknown:
                        raise ValueError("対応する案件を特定できない共有履歴があります．移行を止めます．")
                _apply_releases(releases_db, plan)
                if plan.get("gas_map") and "publication_intents" in tables(db):
                    for old_id, identity in plan["gas_map"].items():
                        db.execute("UPDATE publication_intents SET project_id=? WHERE project_id=?", (identity, old_id))
            # v5 was rebuilt from the current template and v6 was bumped
            # above; v7 (and a v8 missing the table) only gains the new table.
            _ensure_pre_send_table(db)
            if version == 7:
                db.execute(f"PRAGMA user_version={access.HISTORY_VERSION}")
            check(db)
            if releases_db is not None:
                check(releases_db)
            if (
                _state(db) == before
                and (releases_db is None or _state(releases_db) == releases_before)
                and not (plan and (plan.get("created_markers") or plan["gas_moves"]))
            ):
                db.rollback()
                if releases_db is not None:
                    releases_db.rollback()
                shutil.rmtree(directory)
                return None, None
            backups_started = True
            for incomplete, final in saved:
                incomplete.rename(final)
            # Move the private GAS folders before either commit: a failed move
            # rolls both transactions back and renames what already moved back.
            # Committing history first keeps the registry's old-to-new mapping
            # available on a re-run after a crash between the two commits (the
            # folder rename is then already done and the plan resumes it).
            moved = []
            try:
                for old_root, new_root in plan.get("gas_moves", []) if plan else []:
                    old_root.rename(new_root)
                    moved.append((old_root, new_root))
            except BaseException:
                restored = True
                for old_root, new_root in reversed(moved):
                    try:
                        new_root.rename(old_root)
                    except OSError:
                        restored = False
                # Fully restored: markers may go. Otherwise some folders stay
                # at the new identity and a re-run must resume under it.
                moves_settled_away = not restored
                raise
            moves_settled_away = bool(moved)
            db.commit()
            history_committed = True
            if releases_db is not None:
                try:
                    releases_db.commit()
                except BaseException as exc:
                    raise PartialMigrationError(
                        "履歴DBは移行済みですが，releases.sqlite の確定に失敗しました．"
                        "処理を停止したまま scripts/migrate_history.py を再実行してください．"
                        "移行は完了していません．"
                    ) from exc
        except BaseException:
            if releases_db is not None:
                releases_db.rollback()
            if not history_committed and not moves_settled_away and plan is not None:
                # Both transactions roll back and the folder layout is the
                # original one, so markers created by this run go with them.
                for marker, identity in plan.get("created_markers", []):
                    try:
                        if marker.read_text(encoding="ascii").strip() == identity:
                            marker.unlink()
                    except OSError, ValueError:
                        pass
            if not history_committed and not backups_started:
                shutil.rmtree(directory, ignore_errors=True)
            raise
        finally:
            if releases_db is not None:
                releases_db.close()
    return saved[0][1], (saved[1][1] if len(saved) > 1 else None)


if __name__ == "__main__":
    require_person()
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        sys.exit("引数を付けずに対話端末から実行してください．")
    if (
        input(
            "管理画面を閉じ，受信プロセスとすべての依頼が停止していることを確認してください．"
            "履歴DBとGAS登録記録とGAS配置フォルダを現行形式へ移行するには yes と入力してください． "
        )
        != "yes"
    ):
        sys.exit("移行を中止しました．")
    try:
        saved, saved_releases = migrate(access.home())
    except access.Busy:
        sys.exit("ほかの処理が実行中です．移行を中止しました．")
    except PartialMigrationError as exc:
        sys.exit(str(exc))
    except (OSError, sqlite3.Error, ValueError) as exc:
        sys.exit(f"移行を完了できませんでした．{exc}")
    if saved is None:
        print("移行済みです．何も変更していません（バックアップも作っていません）．")
        sys.exit()
    print(f"移行が完了しました．旧DBの保存先　{saved}")
    if saved_releases is not None:
        print(f"旧GAS登録記録の保存先　{saved_releases}")
