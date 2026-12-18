"""履歴DBをv6からv7へ一度だけ更新する．"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile

from spsheet_core import access


def check(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute(
        "PRAGMA foreign_key_check"
    ).fetchone():
        raise ValueError("履歴DBの整合性を確認できません．")


def tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def table_counts(db):
    counts = {}
    for name in tables(db):
        quoted = '"' + name.replace('"', '""') + '"'
        counts[name] = db.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
    return counts


def validate(db):
    version, = db.execute("PRAGMA user_version").fetchone()
    if access.HISTORY_VERSION == 7 and version == 5:
        raise ValueError("このDBはv5です．先に scripts/migrate_v5_to_v6.py で移行してから実行してください．")
    if access.HISTORY_VERSION != 7 or version != 6:
        raise ValueError("移行元はv6，移行先はv7に限ります．v5より前は版を順に更新してください．")
    check(db)
    actual = tables(db)
    required = {
        "rules", "managed", "jobs", "reservations", "headers", "appends", "settings",
        "disclosures", "books", "disclosure_prefs", "policy_rev", "policy_global",
        "attempts", "reservation_owners", "append_reservations", "gas_candidate_intents",
        "append_attempts", "new_append_authorizations", "publication_intents",
        "attempt_reasons", "attempt_stages",
    }
    if not required <= actual:
        raise ValueError("v0.6.0の履歴DBとテーブル構成が異なります．")
    if db.execute("SELECT id FROM policy_global").fetchall() != [(1,)]:
        raise ValueError("許可設定の版を確認できません．")


def migrate(folder):
    path = access.runtime_database(folder)
    if (folder.is_symlink() or folder.is_junction() or path.is_symlink()
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("移行元の history.sqlite が見つからないか，リンクになっています．")
    uri = path.absolute().as_uri()
    with access.exclusive(folder), closing(
        sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0)
    ) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        validate(db)
        directory = Path(tempfile.mkdtemp(prefix="backup-v6-", dir=folder))
        target = directory / "incomplete.sqlite"
        # A committed snapshot is copied while the write lock excludes updates.
        with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as source, closing(
            sqlite3.connect(target)
        ) as backup:
            source.backup(backup)
            validate(backup)
            backup.execute("PRAGMA query_only=ON")
            before = table_counts(backup)
            db.execute("PRAGMA user_version=7")
            validate_v7(db)
            if before != table_counts(db):
                raise ValueError("履歴DBの移行前後でテーブルまたは件数が一致しません．")
            check(db)
        target = target.rename(directory / path.name)
    return target


def validate_v7(db):
    if db.execute("PRAGMA user_version").fetchone() != (7,):
        raise ValueError("履歴DBの版を更新できませんでした．")
    check(db)


if __name__ == "__main__":
    if len(sys.argv) != 1 or not sys.stdin.isatty():
        sys.exit("引数を付けずに対話端末から実行してください．")
    if input("管理画面を閉じ，受信プロセスとすべての依頼が停止していることを確認してください．履歴DBをv6からv7へ移行するには yes と入力してください． ") != "yes":
        sys.exit("移行を中止しました．")
    try:
        saved = migrate(access.home())
    except access.Busy:
        sys.exit("ほかの処理が実行中です．移行を中止しました．")
    except (OSError, sqlite3.Error, ValueError) as exc:
        sys.exit(f"移行を完了できませんでした．{exc}")
    print(f"履歴DBをv7に移行しました．旧DBの保存先　{saved}")
