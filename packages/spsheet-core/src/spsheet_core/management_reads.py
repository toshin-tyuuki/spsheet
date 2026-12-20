"""Batched read models for the management dashboard."""
from dataclasses import dataclass
import time

from . import access

BOOKS = """SELECT book FROM books UNION SELECT book FROM jobs UNION SELECT book FROM rules
UNION SELECT book FROM headers UNION SELECT book FROM appends
UNION SELECT book FROM disclosures UNION SELECT book FROM managed
UNION SELECT book FROM attempts"""


@dataclass(frozen=True)
class Overview:
    books: tuple
    titles: dict
    policies: dict
    paused: bool


def overview(store):
    """Read all book list data in four queries, regardless of how many books exist.

    The lightweight policy snapshots are display summaries only; never use them as
    expected revisions for compare_update.
    """
    db = store.db
    rows = db.execute(
        "WITH all_books(book) AS (" + BOOKS + ") "
        "SELECT m.book, COALESCE(b.title, '') FROM all_books m "
        "LEFT JOIN books b ON b.book=m.book ORDER BY m.book"
    ).fetchall()
    books = tuple(book for book, _title in rows)
    titles = {book: title for book, title in rows if title}
    rules = {}
    for book, action, mode, expires in db.execute("SELECT book,action,mode,expires FROM rules"):
        rules.setdefault(book, []).append((action, mode, expires))
    levels = {}
    for book, kind, value in db.execute(
            "SELECT book,'ceiling',level FROM disclosures UNION ALL "
            "SELECT book,'auto',auto_level FROM disclosure_prefs"):
        levels.setdefault(book, {})[kind] = value
    paused = bool(db.execute(
        "SELECT 1 FROM settings WHERE name='paused' AND value=1").fetchone())
    now = int(time.time())
    policies = {}
    for book in books:
        values = levels.get(book, {})
        ceiling = values.get("ceiling", "limited")
        preference = values.get("auto")
        auto = access._auto_disclosure(ceiling, preference)
        policies[book] = access.PolicySnapshot(
            book, 0, 0, now, ceiling, auto, preference, paused,
            tuple(sorted(rules.get(book, ()))), (), (),
        )
    return Overview(books, titles, policies, paused)


def vetoed_attempt_ids(store):
    """Return all attempts whose recorded reason is the fixed vetoed code."""
    return {row[0] for row in store.db.execute(
        "SELECT attempt_id FROM attempt_reasons WHERE reason='vetoed'")}
