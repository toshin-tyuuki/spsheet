"""人が運用停止中に一度だけ実行する履歴DBとGAS登録記録の一発移行．

v5・v6・v7のどの版の履歴DBからでも現行形式へ移す．旧形式の開示設定は
実効値のまま明示値へ固定し（旧「渡せる範囲の上限」の表と登録行専用の
タブ名設定は捨てる．タブ名は移行後に構造の自動承認に従う），
旧GAS共有記録は無効化して再共有を要する状態にし，
旧絶対パスで登録された仮名の鍵と索引は案件IDへ移す．
旧追記キーは，単一操作の試行だけ正規キーと一致することを証明できるため
そのまま v3 へ移し，証明できない適用済みの追記があるブックは追記を
自動承認から確認必須へ締めて移す．
未解決の旧追記試行や競合など変換できない記録があれば，元のDBを変えずに止まる．
再実行しても安全である（移行済みのDBでは何も変えない）．
"""
from contextlib import closing
from pathlib import Path
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile

from spsheet_core import access

POST_V5_TABLES = frozenset({"write_vetoes", "write_veto_members", "write_veto_labels"})
MIGRATED_MARKER = "compat_migrated_v1"
PROJECT_ID_FILE = ".spsheet-project-id"
_READ_LABELS = frozenset(access.Store.READ_VETOES.values())
_PROJECT_ID = re.compile(r"project-[0-9A-Za-z]+")
_AUTO_INDEPENDENT_PREFIX = "auto_full_independent:"


def check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone():
        raise ValueError("履歴DBの整合性を確認できません．")


def tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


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
    if actual - {"disclosures"} not in (expected, expected - {"retry_attempts"}) or old.execute("""
        SELECT 1 FROM sqlite_schema WHERE type='view'
            OR (type='trigger' AND name NOT GLOB 'guard_v4_*')
    """).fetchone():
        raise ValueError("v0.5.1の履歴DBとテーブル構成が異なります．")
    for name in v5_shared & actual:
        if _columns(old, name) != _columns(template, name):
            raise ValueError(f"{name} の列定義が異なります．")
    check(old)
    if old.execute("SELECT id FROM policy_global").fetchall() != [(1,)]:
        raise ValueError("許可設定の版を確認できません．")


_REQUIRED_TABLES = {
    "rules", "managed", "jobs", "reservations", "headers", "appends", "settings",
    "books", "disclosure_prefs", "policy_rev", "policy_global",
    "attempts", "reservation_owners", "append_reservations", "gas_candidate_intents",
    "append_attempts", "new_append_authorizations", "publication_intents",
    "attempt_reasons", "attempt_stages",
}


def validate_v6_v7(db, version):
    if not _REQUIRED_TABLES <= tables(db):
        raise ValueError("履歴DBのテーブル構成が異なります．")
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
        raise ValueError("旧形式の追記（append:v2）の未解決の試行があります．履歴と各タブの末尾を照合してから移行してください．")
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
    """Mirror of the deleted body check: a memberless pre-members Sheets fingerprint."""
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
            "SELECT semantic_key,attempt_id,book FROM append_attempts WHERE semantic_key GLOB 'append:v2:*'"):
        note(key, (attempt_id,), book)
    for key, owner, book, selected in db.execute(
            "SELECT semantic_key,owner_attempt,book,selected_op_ids FROM append_reservations "
            "WHERE semantic_key GLOB 'append:v2:*'"):
        try:
            single = len(json.loads(selected)) == 1
        except (TypeError, ValueError):
            single = False
        note(key, (owner,), book, single)
    for key, prior, consumed, book in db.execute(
            "SELECT semantic_key,prior_attempt_id,consumed_attempt_id,book "
            "FROM new_append_authorizations WHERE semantic_key GLOB 'append:v2:*'"):
        note(key, (prior, consumed), book)
    attempts = {}
    if linked:
        ids = sorted({attempt_id for entry in linked.values() for attempt_id in entry["attempts"]})
        slots = ",".join("?" for _ in ids)
        for attempt_id, selected_count, state, effect, book in db.execute(
                f"SELECT attempt_id,selected_count,state,effect,book FROM attempts WHERE attempt_id IN ({slots})", ids):
            attempts[attempt_id] = (selected_count, state, effect, book)
    provable, review_books = set(), set()
    for key, entry in linked.items():
        if entry["single"] or any(attempts.get(attempt_id, (None,))[0] == 1
                                  for attempt_id in entry["attempts"]):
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
    prefs = dict(db.execute("SELECT book,auto_level FROM disclosure_prefs")) \
        if "disclosure_prefs" in present else {}
    independent = {name[len(_AUTO_INDEPENDENT_PREFIX):]
                   for name, in db.execute("SELECT name FROM settings WHERE name GLOB 'auto_full_independent:*'")} \
        if "settings" in present else set()
    return ceilings, prefs, independent


def _apply_semantics(db, state=None):
    """Materialize legacy effective disclosure values, drop the ceiling table, convert append keys."""
    if state is None:
        state = _disclosure_state(db)
    ceilings, prefs, independent = state
    for book in set(ceilings) | set(prefs):
        effective = "full" if prefs.get(book) == "full" and (
            ceilings.get(book, "limited") == "full" or book in independent) else "limited"
        db.execute("INSERT OR REPLACE INTO disclosure_prefs VALUES(?,?)", (book, effective))
    db.execute("DELETE FROM settings WHERE name GLOB 'auto_full_independent:*'")
    # The dedicated registered-range tab-name choice is gone: ranges now follow
    # the structure auto approval, so the stored rows are discarded (a range
    # that showed the real name may return to a pseudonym after migration).
    db.execute("DELETE FROM settings WHERE name GLOB 'header_tab_names:*'")
    _provable, review_books = _legacy_append_classification(db)
    for table in ("append_reservations", "append_attempts", "new_append_authorizations"):
        db.execute(f"UPDATE {table} SET semantic_key='append:v3:' || substr(semantic_key, 11) "
                   "WHERE semantic_key GLOB 'append:v2:*'")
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


def _migrated(db):
    return bool(db.execute("SELECT 1 FROM settings WHERE name=? AND value=1", (MIGRATED_MARKER,)).fetchone()) \
        if "settings" in tables(db) else False


def rebuild(db, backup, template):
    # Rebuild under the original SQLite write lock. No file swap or stale WAL.
    original = tables(backup)
    for name in original:
        db.execute(f'DROP TABLE "{name}"')
    for sql, in template.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY rowid"):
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
    except (TypeError, ValueError):
        return False
    return (isinstance(record, dict) and set(record) == {"files", "revealed_books"}
            and isinstance(record["files"], dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in record["files"].items())
            and isinstance(record["revealed_books"], list)
            and all(isinstance(b, str) and b for b in record["revealed_books"])
            and len(set(record["revealed_books"])) == len(record["revealed_books"]))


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


def _plan_releases(db):
    """Validate releases.sqlite and return the conversion plan (no writes yet)."""
    present = tables(db)
    for name, columns in (("gas_originals", ("path", "files")),
                          ("project_keys", ("project", "key")),
                          ("name_index", ("project", "slot", "entries"))):
        if name in present and [row[1] for row in _columns(db, name)] != list(columns):
            raise ValueError(f"{name} の列定義が未知の形式です．")
    check(db)
    plan = {"drop_gas": [], "markers": [], "key_moves": [], "drop_keys": [],
            "index_merges": {}, "has_index": "name_index" in present}
    if "gas_originals" in present:
        for path, text in db.execute("SELECT path,files FROM gas_originals"):
            if not _valid_gas_record(text):
                plan["drop_gas"].append(path)
    if "project_keys" not in present:
        return plan
    keys = dict(db.execute("SELECT project,key FROM project_keys"))
    index = {}
    if "name_index" in present:
        for project, slot, entries in db.execute("SELECT project,slot,entries FROM name_index"):
            index.setdefault(project, {})[slot] = json.loads(entries)
    for legacy in sorted(p for p in keys if not _PROJECT_ID.fullmatch(p or "")):
        root = Path(legacy or "")
        if not root.is_absolute():
            raise ValueError("旧絶対パスで登録された仮名記録の案件フォルダを特定できません．移行を止めます．")
        identity, fresh = _marker_identity(root)
        if identity == legacy:
            continue
        if fresh:
            plan["markers"].append((root / PROJECT_ID_FILE, identity))
        if identity in keys:
            if keys[identity] != keys[legacy]:
                raise ValueError("旧絶対パスの仮名鍵と案件IDの仮名鍵が衝突します．移行を止めます．")
            plan["drop_keys"].append(legacy)
        else:
            plan["key_moves"].append((legacy, identity))
        merged = dict(index.get(identity, {}))
        for slot, entries in index.get(legacy, {}).items():
            current = merged.get(slot, {})
            if any(d in current and current[d] != label for d, label in entries.items()):
                raise ValueError("旧絶対パスの仮名索引が案件IDの索引と衝突します．移行を止めます．")
            merged[slot] = {**current, **entries}
        plan["index_merges"][identity] = (legacy, merged)
    return plan


def _apply_releases(db, plan):
    for path in plan["drop_gas"]:
        db.execute("DELETE FROM gas_originals WHERE path=?", (path,))
    for marker, identity in plan["markers"]:
        with open(marker, "x", encoding="ascii", newline="\n") as out:
            out.write(identity + "\n")
    for legacy, identity in plan["key_moves"]:
        db.execute("UPDATE project_keys SET project=? WHERE project=?", (identity, legacy))
    for legacy in plan["drop_keys"]:
        db.execute("DELETE FROM project_keys WHERE project=?", (legacy,))
    if plan["has_index"]:
        for identity, (legacy, merged) in plan["index_merges"].items():
            db.execute("DELETE FROM name_index WHERE project IN (?,?)", (identity, legacy))
            for slot, entries in merged.items():
                db.execute("INSERT OR REPLACE INTO name_index VALUES (?,?,?)",
                           (identity, slot, json.dumps(entries, ensure_ascii=False)))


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

    Returns (history_backup, releases_backup_or_None). On any refusal the
    original databases are unchanged (all work happens in transactions that
    are rolled back, with pre-write validation of every stop condition).
    """
    folder = Path(folder)
    path = _private_db(folder, "history.sqlite")
    if path is None:
        raise ValueError("移行元の history.sqlite が見つかりません．")
    releases_path = _private_db(folder, "releases.sqlite")
    uri = path.absolute().as_uri()
    with access.exclusive(folder), closing(access.Store(":memory:").db) as template, closing(
        sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0)
    ) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        version, = db.execute("PRAGMA user_version").fetchone()
        if version not in (5, 6, 7) or access.HISTORY_VERSION != 7:
            raise ValueError("対応していない履歴DBの版です．v5・v6・v7以外は移行できません．")
        if version == 5:
            validate_v5(db, template)
        else:
            validate_v6_v7(db, version)
        already = _migrated(db)
        if not already:
            validate_semantics(db, version)
        directory = Path(tempfile.mkdtemp(prefix="backup-", dir=folder))
        saved = []
        plan = None
        releases_db = None
        disclosure_state = None
        try:
            # A second connection reads the committed snapshot while writers are excluded.
            with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source, closing(
                sqlite3.connect(directory / "incomplete-history.sqlite")
            ) as backup:
                source.backup(backup)
                if version == 5:
                    validate_v5(backup, template)
                else:
                    validate_v6_v7(backup, version)
                if not already:
                    validate_semantics(backup, version)
                backup.execute("PRAGMA query_only=ON")
                if version == 5:
                    # The rebuild discards the legacy ceiling table, so keep its
                    # values from the snapshot for materialization below.
                    disclosure_state = _disclosure_state(backup)
                    rebuild(db, backup, template)
                    db.execute("PRAGMA user_version=7")
                elif version == 6:
                    db.execute("PRAGMA user_version=7")
            saved.append((directory / "incomplete-history.sqlite", directory / path.name))
            if releases_path is not None:
                ruri = releases_path.absolute().as_uri()
                releases_db = sqlite3.connect(ruri + "?mode=rw", uri=True, timeout=0)
                releases_db.execute("PRAGMA trusted_schema=OFF")
                releases_db.execute("BEGIN IMMEDIATE")
                with closing(sqlite3.connect(ruri + "?mode=ro", uri=True)) as source, closing(
                    sqlite3.connect(directory / "incomplete-releases.sqlite")
                ) as backup:
                    source.backup(backup)
                    backup.execute("PRAGMA query_only=ON")
                    plan = _plan_releases(backup)
                saved.append((directory / "incomplete-releases.sqlite",
                              directory / releases_path.name))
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
                _apply_releases(releases_db, plan)
            check(db)
            if releases_db is not None:
                check(releases_db)
            for incomplete, final in saved:
                incomplete.rename(final)
            # Releases commits first; the history transaction commits on context
            # exit. A crash between the two is recovered by re-running: both
            # halves are idempotent and the marker guards history re-runs.
            if releases_db is not None:
                releases_db.commit()
        except BaseException:
            if releases_db is not None:
                releases_db.rollback()
            raise
        finally:
            if releases_db is not None:
                releases_db.close()
    return saved[0][1], (saved[1][1] if len(saved) > 1 else None)


if __name__ == "__main__":
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        sys.exit("引数を付けずに対話端末から実行してください．")
    if input("管理画面を閉じ，受信プロセスとすべての依頼が停止していることを確認してください．"
             "履歴DBとGAS登録記録を現行形式へ移行するには yes と入力してください． ") != "yes":
        sys.exit("移行を中止しました．")
    try:
        saved, saved_releases = migrate(access.home())
    except access.Busy:
        sys.exit("ほかの処理が実行中です．移行を中止しました．")
    except (OSError, sqlite3.Error, ValueError) as exc:
        sys.exit(f"移行を完了できませんでした．{exc}")
    print(f"移行が完了しました．旧DBの保存先　{saved}")
    if saved_releases is not None:
        print(f"旧GAS登録記録の保存先　{saved_releases}")
