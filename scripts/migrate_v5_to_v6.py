"""人が運用停止中に一度だけ実行する履歴DBの移行．"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile

from spsheet_core import access
from spsheet_write.engine import Store


def check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone():
        raise ValueError("履歴DBの整合性を確認できません．")


def tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


POST_V5_TABLES = frozenset({"write_vetoes", "write_veto_members", "write_veto_labels"})


def validate(old, template):
    # The current schema template adds write_vetoes and write_veto_members on top
    # of v0.5.1/v0.6.0 tables. Validate against the v0.5.1 table set, then leave
    # the rebuilt database at v6 for migrate_v6_to_v7.
    if access.HISTORY_VERSION != 7 or old.execute("PRAGMA user_version").fetchone() != (5,):
        raise ValueError("移行元はv5，移行先はv6に限ります．")
    template_tables = tables(template)
    if not POST_V5_TABLES <= template_tables:
        raise ValueError("現行の履歴DBテンプレートの構成を確認できません．")
    v5_shared = template_tables - POST_V5_TABLES
    expected = v5_shared | {"legacy_job_aliases"}
    actual = tables(old)
    if actual not in (expected, expected - {"retry_attempts"}) or old.execute("""
        SELECT 1 FROM sqlite_schema WHERE type='view'
            OR (type='trigger' AND name NOT GLOB 'guard_v4_*')
    """).fetchone():
        raise ValueError("v0.5.1の履歴DBとテーブル構成が異なります．")
    for name in v5_shared & actual:
        sql = f'PRAGMA table_info("{name}")'
        if old.execute(sql).fetchall() != template.execute(sql).fetchall():
            raise ValueError(f"{name} の列定義が異なります．")
    check(old)
    if old.execute("SELECT id FROM policy_global").fetchall() != [(1,)]:
        raise ValueError("許可設定の版を確認できません．")
    # An old digest alone cannot reconstruct the original tab IDs or typed rows.
    if old.execute("""
        SELECT 1 FROM legacy_job_aliases
        UNION ALL SELECT 1 FROM append_reservations r LEFT JOIN attempts a
            ON a.attempt_id=r.owner_attempt AND a.book=r.book
            WHERE a.attempt_id IS NULL OR r.semantic_key NOT GLOB 'append:v2:*'
        UNION ALL SELECT 1 FROM append_attempts WHERE semantic_key NOT GLOB 'append:v2:*'
        UNION ALL SELECT 1 FROM new_append_authorizations WHERE semantic_key NOT GLOB 'append:v2:*'
        UNION ALL SELECT 1 FROM reservations r LEFT JOIN reservation_owners o USING(digest)
            LEFT JOIN attempts a ON a.attempt_id=o.owner_attempt WHERE a.attempt_id IS NULL
        UNION ALL SELECT 1 FROM jobs j LEFT JOIN reservation_owners o USING(digest)
            WHERE j.digest NOT GLOB 'read-*' AND j.digest NOT GLOB 'att-*' AND o.digest IS NULL
        LIMIT 1
    """).fetchone():
        raise ValueError("v6で重複を判定できない旧形式の記録があります．旧環境で照合してください．")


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
    db.execute("DELETE FROM settings WHERE name='v4_write_guard'")
    db.execute("PRAGMA user_version=6")
    check(db)


def migrate(folder):
    path = access.runtime_database(folder)
    if (folder.is_symlink() or folder.is_junction() or path.is_symlink()
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("移行元の history.sqlite が見つからないか，リンクになっています．")
    uri = path.absolute().as_uri()
    with access.exclusive(folder), closing(Store(":memory:").db) as template, closing(
        sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0)
    ) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        validate(db, template)
        directory = Path(tempfile.mkdtemp(prefix="backup-v5-", dir=folder))
        target = directory / "incomplete.sqlite"
        # A second connection reads the committed snapshot while writers are excluded.
        with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source, closing(
            sqlite3.connect(target)
        ) as backup:
            source.backup(backup)
            validate(backup, template)
            backup.execute("PRAGMA query_only=ON")
            rebuild(db, backup, template)
        target = target.rename(directory / path.name)
    return target


if __name__ == "__main__":
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        sys.exit("引数を付けずに対話端末から実行してください．")
    if input("管理画面を閉じ，受信プロセスとすべての依頼が停止していることを確認してください．履歴DBをv5からv6へ移行するには yes と入力してください． ") != "yes":
        sys.exit("移行を中止しました．")
    try:
        saved = migrate(access.home())
    except access.Busy:
        sys.exit("ほかの処理が実行中です．移行を中止しました．")
    except (OSError, sqlite3.Error, ValueError) as exc:
        sys.exit(f"移行を完了できませんでした．{exc}")
    print(f"履歴DBをv6に移行しました．旧DBの保存先　{saved}")
