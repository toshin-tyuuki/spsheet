"""Hide credentials in documents that share their text as written.

The detailed structure (structure.extract) and the folder scan (spsheet-auto inventory-share) both
use this, with the detection rules of gas_redact. Only strings are changed, never the keys.
"""

import re

from . import formula, gas_redact

OMITTED = "〈除いた対象のID〉"
WORD = re.compile(r"[A-Za-z0-9_-]+")
MARK = re.compile("\ue000([0-9]+)\ue001")
KEPT = re.compile("\ue000|" + WORD.pattern)  # the first is what a mark starts with


class Cleaner:
    """Hide credentials and the omitted IDs. The known IDs stay, although they look random."""

    def __init__(self, names, known, omitted=()):
        self._omitted = re.compile(
            "|".join(map(re.escape, sorted(filter(None, omitted), key=len, reverse=True))) or r"(?!)"
        )
        context = gas_redact.Context(names, "full", None, full_books=gas_redact.EveryBook())
        self._redactor = gas_redact.Redactor(gas_redact.Scripts(context), "")
        self._known = frozenset(known)
        self.counts = self._redactor.counts

    def omit(self, value):
        return self._omitted.sub(OMITTED, value)

    def text(self, value):
        value = self.omit(value)
        kept = []

        def mark(text):
            kept.append(text)
            return f"\ue000{len(kept) - 1}\ue001"

        marked = KEPT.sub(
            lambda found: mark(found[0]) if found[0] == "\ue000" or found[0] in self._known else found[0], value
        )
        if value.startswith("="):
            marked = self._mark_code(marked, mark)
        before = self.counts.total()
        hidden = self._redactor.free_text(marked)
        if self.counts.total() == before:
            return value  # rebuilding a URL may change how it is written
        return MARK.sub(lambda found: kept[int(found[1])], hidden)

    @staticmethod
    def _mark_code(value, mark):
        """Keep the parts of a formula that only look random, such as =A1+B2+C3+...: no text in them does."""
        look_random = [found for found in gas_redact.TOKEN.findall(value) if gas_redact.high_entropy(found)]
        if not look_random or (authored := formula.authored_text(value)) is None:
            return value
        texts = [
            found for _, text in authored for found in gas_redact.TOKEN.findall(text) if gas_redact.high_entropy(found)
        ]
        code = {
            found
            for found in look_random
            if not gas_redact.SECRET_PATTERNS.search(found) and not any(text in found for text in texts)
        }
        return gas_redact.TOKEN.sub(lambda found: mark(found[0]) if found[0] in code else found[0], value)

    def __call__(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self(item) for item in value]
        if isinstance(value, dict):
            return {key: self(item) for key, item in value.items()}
        return value
