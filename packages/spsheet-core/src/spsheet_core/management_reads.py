"""Batched read models for the management dashboard."""

import time
from dataclasses import dataclass

from . import access

BOOKS = """SELECT book FROM books UNION SELECT book FROM jobs UNION SELECT book FROM rules
UNION SELECT book FROM headers UNION SELECT book FROM appends
UNION SELECT book FROM managed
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
    for book, value in db.execute("SELECT book,auto_level FROM disclosure_prefs"):
        levels[book] = value
    setting_names = [name for (name,) in db.execute("SELECT name FROM settings WHERE value=1")]
    paused = "paused" in setting_names
    now = int(time.time())
    policies = {}
    for book in books:
        preference = levels.get(book)
        auto = access._auto_disclosure(preference)
        policies[book] = access.PolicySnapshot(
            book,
            0,
            0,
            now,
            auto,
            preference,
            paused,
            tuple(sorted(rules.get(book, ()))),
            (),
            (),
        )
    return Overview(books, titles, policies, paused)


def vetoed_attempt_ids(store):
    """Return all attempts whose recorded reason is the fixed vetoed code."""
    return {row[0] for row in store.db.execute("SELECT attempt_id FROM attempt_reasons WHERE reason='vetoed'")}
