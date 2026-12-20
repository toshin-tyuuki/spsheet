"""Shared integrity checks for the one-shot history DB migrations."""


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
