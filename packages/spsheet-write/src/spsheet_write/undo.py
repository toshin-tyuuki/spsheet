"""Pure undo conversion for applied existing-tab value/note writes.

Builds the ``record_undo_snapshot`` payload from the just-before-send
``Reviewed`` of a selected plan, builds a normal in-memory ``ChangePlan``
that restores the recorded fields, and checks a later ``Reviewed`` against
the stored applied-state digest. No I/O happens here; the caller stores the
payload and passes the built plan through the ordinary review/send path.

Recorded ``observed`` holds only targeted fields: value keys for a write
target (``{}`` when the cell was blank) and ``"note"`` for a note target
(``""`` when there was no note). A cell targeted by both whose recorded
value would be blank cannot be recorded, because a note-only record has
the same shape and the two cannot be told apart afterwards. If any
targeted cell cannot be recorded, the whole attempt is ineligible and no
partial payload is returned.
"""

import hashlib
import json
import math
import re
from dataclasses import dataclass

from spsheet_core import cell, column_number
from spsheet_core.access import UNDO_MAX_BYTES, UNDO_MAX_CELLS

from .changes import ChangePlan, ReviewError, canonical, entered

__all__ = [
    "ExcludedCell",
    "UndoBuild",
    "ParsedUndo",
    "build_undo_payload",
    "parse_undo_payload",
    "build_undo_plan",
    "check_undo_conflicts",
    "matches_applied_state",
]

_VALUE_KEYS = ("stringValue", "numberValue", "boolValue", "formulaValue")
_RANGE = re.compile(r"([A-Z]{1,3})([1-9][0-9]*)(?::([A-Z]{1,3})([1-9][0-9]*))?")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_PLAN_CHANGES = 500


@dataclass(frozen=True)
class ExcludedCell:
    """One cell/field left out of the snapshot; carries no cell content."""

    gid: int
    row: int
    col: int
    field: str  # "value", "note" or "cell"
    reason: str


@dataclass(frozen=True)
class UndoBuild:
    payload: str | None
    applied_digest: str | None
    cell_count: int
    excluded: tuple[ExcludedCell, ...]
    reason: str | None  # code when payload is None; never contains values


@dataclass(frozen=True)
class ParsedUndo:
    cells: tuple[tuple[int, int, int, dict], ...]
    applied_digest: str


def _value_ok(value):
    """One entered value in the shape Sheets returns and the undo store allows."""
    if not isinstance(value, dict) or len(value) > 1 or not set(value) <= set(_VALUE_KEYS):
        return False
    if not value:
        return True
    key, item = next(iter(value.items()))
    if key in ("stringValue", "formulaValue"):
        return isinstance(item, str)
    if key == "boolValue":
        return type(item) is bool
    return type(item) in (int, float) and math.isfinite(item)


def _normalized(value):
    """Copy with integral floats as ints and empty strings as blank, so equal states digest alike."""
    result = dict(value)
    number = result.get("numberValue")
    if type(number) is float and number.is_integer() and abs(number) <= 2**53 - 1:
        result["numberValue"] = int(number)
    if result.get("stringValue") == "":
        del result["stringValue"]
    return result


def _digest(applied):
    """SHA-256 hex over (gid, row, col, applied observed) in the given order."""
    hasher = hashlib.sha256()
    for gid, row, col, observed in applied:
        hasher.update(canonical([gid, row, col, _normalized(observed)]) + b"\n")
    return hasher.hexdigest()


def _fields_of(observed):
    """(value targeted, note targeted) inferred from one recorded observed."""
    note = "note" in observed
    value = not observed or any(key in observed for key in _VALUE_KEYS)
    return value, note


def _previous_of(source):
    previous = getattr(source, "previous", source)
    return previous if isinstance(previous, dict) else None


def rect_bounds(text):
    """(top, left, bottom, right) 0-based inclusive, or None for any other shape."""
    if not isinstance(text, str):
        return None
    match = _RANGE.fullmatch(text)
    if not match:
        return None
    left, top, right, bottom = match.groups()
    top, left = int(top) - 1, column_number(left) - 1
    bottom = int(bottom) - 1 if bottom else top
    right = column_number(right) - 1 if right else left
    if bottom < top or right < left:
        return None
    return top, left, bottom, right


def build_undo_payload(plan, reviewed):
    """Undo payload for a selected trial of existing-tab write/note ops only.

    ``plan`` must be the exact selected plan that was (or will be) sent and
    ``reviewed`` its just-before-send snapshot. Only cells whose targeted
    field actually changed are recorded. Any other operation, a new-tab
    target, an over-limit target set, one or more excluded cells, or
    malformed input yields ``UndoBuild(payload=None, ...)`` instead of
    raising; per-cell exclusion reasons are kept in ``excluded``.
    """
    excluded = []
    try:
        return _build(plan, reviewed, excluded)
    except Exception:
        return UndoBuild(None, None, 0, tuple(excluded), "invalid_input")


def _build(plan, reviewed, excluded):
    tabs = getattr(plan, "tabs", None)
    changes = getattr(plan, "changes", None)
    previous = _previous_of(reviewed)
    if not isinstance(tabs, dict) or not isinstance(changes, list) or not changes or previous is None:
        return UndoBuild(None, None, 0, tuple(excluded), "invalid_input")
    targets = {}
    for item in changes:
        if not isinstance(item, dict) or item.get("sheet") not in tabs:
            return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
        gid = tabs[item["sheet"]]
        bounds = rect_bounds(item.get("range"))
        if type(gid) is not int or gid < 0 or bounds is None:
            return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
        top, left, bottom, right = bounds
        op = item.get("op")
        if op == "write":
            rows = item.get("values")
            if not isinstance(rows, list) or len(rows) != bottom - top + 1:
                return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
            for offset, row in enumerate(rows):
                if not isinstance(row, list) or len(row) != right - left + 1:
                    return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
                for side, value in enumerate(row):
                    key = (gid, top + offset, left + side)
                    cell = targets.get(key)
                    if cell is None:
                        if len(targets) >= UNDO_MAX_CELLS:
                            return UndoBuild(None, None, 0, tuple(excluded), "too_many_cells")
                        cell = targets[key] = {}
                    if "value" in cell:
                        return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
                    cell["value"] = entered(value)
        elif op == "note":
            text = item.get("text")
            if text is not None and not (
                isinstance(text, str) and len(text) <= 50000 and all(c.isprintable() or c in "\n\t" for c in text)
            ):
                return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
            for row in range(top, bottom + 1):
                for col in range(left, right + 1):
                    key = (gid, row, col)
                    cell = targets.get(key)
                    if cell is None:
                        # Bail before expanding a huge note range into every
                        # targeted cell; targets stay bounded by the limit.
                        if len(targets) >= UNDO_MAX_CELLS:
                            return UndoBuild(None, None, 0, tuple(excluded), "too_many_cells")
                        cell = targets[key] = {}
                    if "note" in cell:
                        return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
                    cell["note"] = text or ""
        else:
            return UndoBuild(None, None, 0, tuple(excluded), "unsupported_trial")
    cells, applied = [], []
    for gid, row, col in sorted(targets):
        target = targets[(gid, row, col)]
        entry = previous.get((gid, row, col), {})
        if not isinstance(entry, dict):
            excluded.append(ExcludedCell(gid, row, col, "cell", "malformed_cell"))
            continue
        if "pivotTable" in entry or "dataSourceTable" in entry:
            excluded.append(ExcludedCell(gid, row, col, "cell", "generated_table"))
            continue
        value_before = entry.get("userEnteredValue", {})
        note_before = entry.get("note", "")
        include_value = include_note = False
        if "value" in target:
            if not _value_ok(value_before):
                excluded.append(ExcludedCell(gid, row, col, "value", "malformed_value"))
            elif entry.get("chipRuns"):
                excluded.append(ExcludedCell(gid, row, col, "value", "chip"))
            elif entry.get("textFormatRuns"):
                excluded.append(ExcludedCell(gid, row, col, "value", "text_runs"))
            elif "effectiveValue" in entry and not value_before:
                excluded.append(ExcludedCell(gid, row, col, "value", "computed_only"))
            elif target["value"] != value_before:
                include_value = True
        if "note" in target:
            if not isinstance(note_before, str):
                excluded.append(ExcludedCell(gid, row, col, "note", "malformed_note"))
            elif target["note"] != note_before:
                include_note = True
        if include_value and include_note and not value_before:
            excluded.append(ExcludedCell(gid, row, col, "cell", "ambiguous_blank"))
            continue
        if not (include_value or include_note):
            continue
        observed, after = {}, {}
        if include_value:
            observed.update(value_before)
            after.update(target["value"])
        if include_note:
            observed["note"] = note_before
            after["note"] = target["note"]
        cells.append([gid, row, col, observed])
        applied.append((gid, row, col, after))
    if excluded:
        # One unrestorable cell makes the whole attempt ineligible; a
        # partial payload would silently restore only part of the trial.
        # The per-cell exclusion reasons above are kept unchanged.
        return UndoBuild(None, None, 0, tuple(excluded), "excluded")
    if not cells:
        return UndoBuild(None, None, 0, tuple(excluded), "empty")
    if len(cells) > UNDO_MAX_CELLS:
        return UndoBuild(None, None, 0, tuple(excluded), "too_many_cells")
    digest = _digest(applied)
    payload = json.dumps(
        {"v": 1, "cells": cells, "applied_digest": digest}, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    if len(payload.encode("utf-8")) > UNDO_MAX_BYTES:
        return UndoBuild(None, None, 0, tuple(excluded), "too_large")
    parse_undo_payload(payload)
    return UndoBuild(payload, digest, len(cells), tuple(excluded), None)


def parse_undo_payload(payload):
    """Validate stored payload text (or its parsed dict) as ``ParsedUndo``.

    Raises ``ReviewError`` with a fixed message on any malformed shape;
    messages never carry cell content.
    """
    try:
        data = json.loads(payload) if isinstance(payload, (str, bytes)) else payload
        if (
            not isinstance(data, dict)
            or set(data) != {"v", "cells", "applied_digest"}
            or type(data["v"]) is not int
            or data["v"] != 1
            or not isinstance(data["applied_digest"], str)
            or not _DIGEST.fullmatch(data["applied_digest"])
        ):
            raise ValueError
        cells = data["cells"]
        if not isinstance(cells, list) or not cells or len(cells) > UNDO_MAX_CELLS:
            raise ValueError
        seen, parsed = set(), []
        for item in cells:
            if not isinstance(item, list) or len(item) != 4:
                raise ValueError
            gid, row, col, observed = item
            if (
                any(type(part) is not int or part < 0 for part in (gid, row, col))
                or (gid, row, col) in seen
                or not isinstance(observed, dict)
                or not set(observed) <= set(_VALUE_KEYS) | {"note"}
            ):
                raise ValueError
            seen.add((gid, row, col))
            value = {key: observed[key] for key in _VALUE_KEYS if key in observed}
            if len(value) > 1 or not _value_ok(value) or ("note" in observed and not isinstance(observed["note"], str)):
                raise ValueError
            parsed.append((gid, row, col, dict(observed)))
        return ParsedUndo(tuple(parsed), data["applied_digest"])
    except ReviewError:
        raise
    except Exception:
        raise ReviewError("戻すための記録を確認できません．", reason="request_invalid") from None


def _rectangles(items):
    """Merge (gid, row, col) -> group-key cells into sorted rectangles."""
    rows = {}
    for (gid, row, col), key in items.items():
        rows.setdefault((gid, key, row), []).append(col)
    spans, open_spans = [], {}
    for (gid, key, row), cols in sorted(rows.items()):
        cols.sort()
        runs, start, last = [], cols[0], cols[0]
        for col in cols[1:]:
            if col == last + 1:
                last = col
            else:
                runs.append((start, last))
                start = last = col
        runs.append((start, last))
        for first, final in runs:
            span = open_spans.get((gid, key, first, final))
            if span is not None and span[1] == row - 1:
                span[1] = row
            else:
                span = [row, row]
                spans.append((gid, key, row, first, final, span))
                open_spans[(gid, key, first, final)] = span
    return sorted((gid, key, first_row, span[1], first, final) for gid, key, first_row, first, final, span in spans)


def _range_text(top, left, bottom, right):
    if top == bottom and left == right:
        return cell(top + 1, left + 1)
    return f"{cell(top + 1, left + 1)}:{cell(bottom + 1, right + 1)}"


def _restored_value(observed):
    if not observed:
        return None
    key, value = next(iter(observed.items()))
    if key == "formulaValue":
        return {"formula": value}
    return value


def build_undo_plan(payload, *, spreadsheet_id, tabs, purpose="適用した変更を取り消す"):
    """Normal in-memory proposal restoring every recorded field.

    ``tabs`` maps existing tab names to gids (the inverse of the recorded
    gids). The whole mapping is validated first, but only tabs recorded in
    the payload enter the result: compiling with live metadata requires
    every plan tab to be a GRID tab, so an unused non-GRID tab mixed into
    ``tabs`` would otherwise stop the undo of unrelated GRID cells. Nothing
    is saved or sent here.
    """
    parsed = parse_undo_payload(payload)
    try:
        if not isinstance(tabs, dict) or not tabs:
            raise ValueError
        names = {}
        for name, gid in tabs.items():
            if type(gid) is not int or gid < 0 or gid in names or not isinstance(name, str):
                raise ValueError
            names[gid] = name
        values, notes = {}, {}
        for gid, row, col, observed in parsed.cells:
            if gid not in names:
                raise KeyError
            value, note = _fields_of(observed)
            if value:
                keep = {key: observed[key] for key in _VALUE_KEYS if key in observed}
                values[(gid, row, col)] = _restored_value(keep)
            if note:
                notes[(gid, row, col)] = observed["note"] or None
        ops = []
        for gid, _, top, bottom, left, right in _rectangles({key: None for key in values}):
            ops.append(
                (
                    gid,
                    top,
                    left,
                    0,
                    {
                        "op": "write",
                        "sheet": names[gid],
                        "range": _range_text(top, left, bottom, right),
                        "values": [
                            [values[(gid, row, col)] for col in range(left, right + 1)]
                            for row in range(top, bottom + 1)
                        ],
                    },
                )
            )
        for gid, grouped, top, bottom, left, right in _rectangles({key: text or "" for key, text in notes.items()}):
            ops.append(
                (
                    gid,
                    top,
                    left,
                    1,
                    {
                        "op": "note",
                        "sheet": names[gid],
                        "range": _range_text(top, left, bottom, right),
                        "text": grouped or None,
                    },
                )
            )
        ops.sort(key=lambda entry: entry[:4])
        if not ops or len(ops) > _MAX_PLAN_CHANGES:
            raise ValueError
        used_gids = {gid for gid, _row, _col, _observed in parsed.cells}
        plan_tabs = {name: gid for name, gid in tabs.items() if gid in used_gids}
        try:
            return ChangePlan(spreadsheet_id, purpose, plan_tabs, [op for *_, op in ops])
        except Exception:
            raise ValueError from None
    except ReviewError:
        raise
    except Exception:
        raise ReviewError("戻す変更案を作成できません．", reason="request_invalid") from None


def _current_digest(parsed, previous):
    if previous is None:
        return None
    applied = []
    for gid, row, col, observed in parsed.cells:
        entry = previous.get((gid, row, col), {})
        if not isinstance(entry, dict):
            return None
        value, note = _fields_of(observed)
        current = {}
        if value:
            entered_now = entry.get("userEnteredValue", {})
            if not _value_ok(entered_now):
                return None
            # Restoring the entered value would overwrite partial formatting,
            # smart chips or a generated table added after the apply, and an
            # effective-only cell has no entered value to restore over. The
            # write snapshot projection keeps presence markers (True) for
            # runs/chips/tables and effectiveValue when it differs from the
            # entered value, so these checks also fire on real Reviewed data.
            # Note-only cells skip them: unrelated values never conflict.
            if entry.get("textFormatRuns") or entry.get("chipRuns"):
                return None
            if "pivotTable" in entry or "dataSourceTable" in entry:
                return None
            if "effectiveValue" in entry and not entered_now:
                return None
            current.update(entered_now)
        if note:
            note_now = entry.get("note", "")
            if not isinstance(note_now, str):
                return None
            current["note"] = note_now
        applied.append((gid, row, col, current))
    return _digest(applied)


def check_undo_conflicts(payload, reviewed):
    """Raise unless every recorded field still holds its applied value.

    ``reviewed`` is a ``Reviewed`` (or its ``previous`` dict) from either the
    review-time snapshot of the undo plan or the fresh just-before-send
    snapshot. One differing recorded cell aborts the whole undo; untracked
    cells and fields never conflict. For a value-targeted cell, partial
    formatting or smart chips added after the apply, a generated table, or
    an effective-only state also conflict, because restoring the value
    would overwrite them; note-only cells ignore value-side state.
    Messages carry no cell content.
    """
    parsed = parse_undo_payload(payload)
    if _current_digest(parsed, _previous_of(reviewed)) != parsed.applied_digest:
        raise ReviewError("適用後に状態が変わっています．戻す変更を中止してください．", reason="observation_changed")


def matches_applied_state(payload, reviewed):
    """Boolean form of ``check_undo_conflicts``; never raises."""
    try:
        check_undo_conflicts(payload, reviewed)
    except Exception:
        return False
    return True
