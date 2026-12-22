"""Build a dependency ledger from local sources a person explicitly points at.

Sources are a trusted local Git clone (only ``.py`` files tracked at ``HEAD``,
read as blobs and parsed statically, never executed), saved structure JSON
files, and shared GAS manifests whose files still match their digests.
Nothing here contacts Google, reads credential files, or executes the Python
it analyzes. The ledger records what each source pointed at, with the file
and line or sheet and range that evidences it, and proposes the next
investigation step. Proposals are text: acquiring anything still goes
through the existing ``request`` flow, where a person decides.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from spsheet_core import ID, projects, unquote_sheet, utf8_stdio

from . import compact, python_refs, redact, review_output, syntax
from . import gas as gas_mod

FORMAT = "spsheet-dependencies-v1"
MAX_PY_FILES = 1000
MAX_FILE_BYTES = 1_000_000
_COMMIT = re.compile(r"[0-9a-f]{40,64}")
_SKIP_DIRS = {".git", "__pycache__", ".mypy_cache", ".pytest_cache", ".tox", ".venv", "venv", "node_modules", ".eggs"}
_CRED_NOUNS = {
    "secret",
    "secrets",
    "token",
    "tokens",
    "credential",
    "credentials",
    "password",
    "passwords",
    "passwd",
    "pwds",
    "pwd",
    "apikey",
    "apikeys",
}
_CRED_QUALIFIERS = {
    "api",
    "key",
    "private",
    "service",
    "account",
    "access",
    "auth",
    "aws",
    "db",
    "database",
    "user",
    "gcp",
    "google",
    "azure",
}
# Pseudonym shapes and their judgements live in redact, next to the
# generation: loose shapes for reading past documents, keyed widths
# (10/24 hex digits) for labels the mask actually generates. A real tab
# that merely starts with ``シート_`` (say ``シート_売上``) is not masked.
_UNCONFIRMED_SHEETS = {"sheet_ref", "range_ref"}
# Target kinds follow gas_redact.FIRST_ARGUMENT / structural(): the manifest
# target is a sheet label for sheet/range APIs, a named-range label for
# getRangeByName, and absent for file/url APIs.
_GAS_TARGET_KINDS = {
    "getSheetByName": "sheet",
    "getName": "sheet",
    "insertSheet": "sheet",
    "setName": "sheet",
    "getRange": "range",
    "getRangeList": "range",
    "getRangeByName": "named",
    "openById": "file",
    "getFileById": "file",
    "getFolderById": "file",
    "openByUrl": "url",
}
LIMITS = [
    "Pythonは実行せず，構文だけを解析する．動的に組み立てたIDやメソッド名は未解決として残る．",
    "Gitの作業ツリーではなくHEADの内容を読むため，未コミットの変更は反映されない．",
    "構造JSONの見出しと承認済みセル値は依存関係の一覧に含めない．未知の項目にある参照は検出できない．",
    "GAS manifestの記録との照合は行わない．ファイルとmanifest内のダイジェストの一致だけを確認する．",
    "GASはmanifestに掲載されたファイルとreferencesだけが対象です．manifestに掲載されていないファイルの参照は検出できません．",
    "提案コマンドは実行しない．取得するかどうかとAIに渡す範囲は既存の依頼で人が決める．",
]


def _entry(
    kind,
    file,
    line,
    api,
    operation,
    spreadsheet,
    sheet,
    cell_range,
    resolved,
    evidence,
    detail=None,
    target=None,
    source_id=None,
):
    entry = {
        "kind": kind,
        "file": file,
        "line": line,
        "api": api,
        "operation": operation,
        "spreadsheet": spreadsheet,
        "sheet": sheet,
        "range": cell_range,
        "resolved": bool(resolved),
        "evidence": evidence,
    }
    if source_id is not None:
        entry["source_id"] = source_id
    if target is not None:
        entry["target"] = target
    if detail:
        entry["detail"] = detail
    return entry


def _is_real_id(value) -> bool:
    return isinstance(value, str) and bool(ID.fullmatch(value))


def _is_unconfirmed_sheet(value) -> bool:
    return isinstance(value, str) and (value in _UNCONFIRMED_SHEETS or value.startswith("〈未解決"))


def _id_resolved(value, claimed) -> bool:
    """A claimed ID resolves only as a real ID or a limited-disclosure book pseudonym.

    Short or otherwise malformed IDs stay unresolved.
    """
    return bool(claimed) and (_is_real_id(value) or redact.is_book_pseudonym(value))


def _strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _is_credential_core(core) -> bool:
    """Whether one path component clearly names credential material.

    Only whole-segment credential nouns (with small qualifiers) count, so
    plain ``passwords.py`` is excluded while a general utility such as
    ``tokenloader.py`` or ``token_loader.py`` is still scanned.
    """
    segments = [seg for seg in re.split(r"[^a-z0-9]+", core.lower()) if seg]
    if not segments:
        return False
    if any(seg in _CRED_NOUNS for seg in segments) and all(
        seg in _CRED_NOUNS or seg in _CRED_QUALIFIERS for seg in segments
    ):
        return True
    return (
        ("api" in segments or "private" in segments)
        and "key" in segments
        and all(seg in _CRED_NOUNS or seg in _CRED_QUALIFIERS for seg in segments)
    ) or segments == ["service", "account"]


def _credential_name(name) -> bool:
    for part in Path(name).parts[:-1]:
        if _is_credential_core(part):
            return True
    stem = Path(name).name.lower()
    if stem.startswith(".env"):
        return True
    core = stem[:-3] if stem.endswith(".py") else stem
    return _is_credential_core(core)


_GIT_UNREADABLE = "指定したフォルダからGitの情報を読み取れませんでした．"
_MAX_BATCH_FILES = 64
_MAX_BATCH_BYTES = 4 * 1024 * 1024


def _git(repo, *args, input_data=None) -> bytes:
    """Run a local Git query without ever fetching missing objects.

    ``--no-lazy-fetch`` (a global option, before the subcommand) stops a
    partial clone from implicitly fetching promisor objects for the trees
    and blobs ``ls-tree``/``cat-file`` touch. A Git without the option
    exits nonzero on it; that failure aborts the ledger instead of
    retrying without the flag, so no call here can reach a remote.
    """
    try:
        proc = subprocess.run(
            ["git", "--no-lazy-fetch", "-C", str(repo), *args],
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )
    except OSError, subprocess.TimeoutExpired:
        raise ValueError("Gitを実行できませんでした．Gitが導入されているか確認してください．") from None
    if proc.returncode != 0:
        raise ValueError(_GIT_UNREADABLE)
    return proc.stdout


def _git_text(repo, *args) -> str:
    try:
        return _git(repo, *args).decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ValueError("Gitの出力の文字コードを確認できませんでした．") from None


def _cat_file_sizes(path, oids):
    """Blob sizes for ``oids`` from one ``cat-file --batch-check`` process.

    Returns a list parallel to ``oids``: the size, or ``None`` when Git
    reports the object missing or malformed. The caller decides when a
    ``None`` aborts the ledger (a missing blob must not silently become
    an excluded file), preserving the per-file count-limit precedence.
    """
    if not oids:
        return []
    out = _git(path, "cat-file", "--batch-check", input_data=("\n".join(oids) + "\n").encode("ascii"))
    lines = out.decode("ascii", "replace").splitlines()
    if len(lines) != len(oids):
        raise ValueError(_GIT_UNREADABLE)
    sizes = []
    for oid, line in zip(oids, lines):
        parts = line.split()
        size = None
        if len(parts) == 3 and parts[0] == oid and parts[1] == "blob":
            try:
                size = int(parts[2])
            except ValueError:
                size = None
        sizes.append(size)
    return sizes


def _cat_file_blobs(path, oids, sizes):
    """Contents for one chunk from a single timed ``cat-file --batch`` run.

    The caller keeps each chunk within the file/byte limits, so the
    captured output stays bounded. Every header (oid, type and size) and
    the trailing LF after each blob are checked; a missing, truncated or
    otherwise malformed response raises instead of excluding the file.
    """
    if not oids:
        return []
    out = _git(path, "cat-file", "--batch", input_data=("\n".join(oids) + "\n").encode("ascii"))
    blobs, offset = [], 0
    for oid, size in zip(oids, sizes):
        end = out.find(b"\n", offset)
        if end < 0:
            raise ValueError(_GIT_UNREADABLE)
        header = out[offset:end].split()
        offset = end + 1
        if len(header) != 3 or header[0] != oid.encode("ascii") or header[1] != b"blob":
            raise ValueError(_GIT_UNREADABLE)
        try:
            header_size = int(header[2])
        except ValueError:
            raise ValueError(_GIT_UNREADABLE) from None
        if header_size != size:
            raise ValueError(_GIT_UNREADABLE)
        data = out[offset : offset + size]
        if len(data) != size or out[offset + size : offset + size + 1] != b"\n":
            raise ValueError(_GIT_UNREADABLE)
        offset += size + 1
        blobs.append(data)
    if offset != len(out):
        raise ValueError(_GIT_UNREADABLE)
    return blobs


def read_python_repo(given, source_id=None):
    """(source info, dependency entries) for the ``.py`` files tracked at HEAD.

    Only the repository root may be given: a subfolder would silently scan
    just part of the tree under paths relative to that subfolder. Git is
    only queried locally (rev-parse/ls-tree/cat-file) with
    ``--no-lazy-fetch``, so missing objects are never fetched implicitly.
    """
    if source_id is None:
        source_id = "python-repo:1"
    path = Path(given)
    if gas_mod._is_link(path):
        raise ValueError("リンク先は指定できません．実フォルダを指定してください．")
    if not path.is_dir():
        raise ValueError("Pythonリポジトリのフォルダがありません．")
    if _git_text(path, "rev-parse", "--is-bare-repository") == "true":
        raise ValueError("ベアリポジトリではなく，作業ツリーのあるクローンを指定してください．")
    top = _git_text(path, "rev-parse", "--show-toplevel")
    try:
        given_root = path.resolve()
        top_root = Path(top).resolve()
    except OSError:
        raise ValueError("リポジトリのルートを確認できませんでした．") from None
    if given_root != top_root:
        raise ValueError("Pythonリポジトリはルートを指定してください．サブフォルダだけを指定することはできません．")
    commit = _git_text(path, "rev-parse", "HEAD")
    if not _COMMIT.fullmatch(commit):
        raise ValueError("HEADのコミットを特定できませんでした．")
    entries, indexed_excluded = [], []
    scanned = 0
    # Read the tree of the commit recorded above, not a moving HEAD, so the
    # ledger's commit always matches the blobs that were actually scanned.
    # Static exclusions (links, skip dirs, credential names) are applied
    # before any blob is queried, so an excluded file's blob is never read.
    candidates = []  # (tree position, name, oid) in ls-tree order
    for position, item in enumerate(_git(path, "ls-tree", "-rz", commit).split(b"\0")):
        if not item:
            continue
        meta, _sep, raw_name = item.partition(b"\t")
        fields = meta.decode("ascii", "replace").split()
        if len(fields) != 3:
            continue
        mode, kind, oid = fields
        name = os.fsdecode(raw_name)
        if kind != "blob" or not name.lower().endswith(".py"):
            continue
        if mode == "120000":
            indexed_excluded.append((position, {"path": name, "reason": "リンクは読みません．"}))
            continue
        if mode not in {"100644", "100755"}:
            indexed_excluded.append((position, {"path": name, "reason": "通常のファイルではありません．"}))
            continue
        if any(part in _SKIP_DIRS for part in Path(name).parts):
            indexed_excluded.append((position, {"path": name, "reason": "対象外のフォルダです．"}))
            continue
        if _credential_name(name):
            indexed_excluded.append((position, {"path": name, "reason": "認証情報らしきファイル名のため読みません．"}))
            continue
        if not _COMMIT.fullmatch(oid):
            indexed_excluded.append((position, {"path": name, "reason": "オブジェクトを確認できませんでした．"}))
            continue
        candidates.append((position, name, oid))
    # One batch-check for every candidate size: oversized blobs are then
    # excluded without their contents ever being read, and a missing blob
    # is remembered rather than silently dropped from the scan.
    sizes = _cat_file_sizes(path, [oid for _pos, _name, oid in candidates])
    # Contents are fetched in chunks of at most _MAX_BATCH_FILES blobs and
    # _MAX_BATCH_BYTES in total, and never more than the remaining number
    # of files that may still be scanned. Each chunk is one timed _git run.
    pending = []  # (position, name, oid, size) awaiting a content chunk
    pending_bytes = 0

    def flush_pending():
        nonlocal scanned, pending_bytes
        if not pending:
            return
        chunk, pending_bytes = list(pending), 0
        pending.clear()
        blobs = _cat_file_blobs(
            path, [oid for _pos, _name, oid, _size in chunk], [size for _pos, _name, _oid, size in chunk]
        )
        for (position, name, _oid, _size), data in zip(chunk, blobs):
            if len(data) > MAX_FILE_BYTES:
                indexed_excluded.append((position, {"path": name, "reason": "大きすぎます．"}))
                continue
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                indexed_excluded.append((position, {"path": name, "reason": "UTF-8として読めません．"}))
                continue
            try:
                refs = python_refs.analyze(text)
            except RecursionError:
                indexed_excluded.append((position, {"path": name, "reason": "構文の深さが上限を超えました．"}))
                continue
            except SyntaxError as exc:
                indexed_excluded.append(
                    (position, {"path": name, "reason": f"構文を解析できません（{exc.lineno or '?'}行）．"})
                )
                continue
            scanned += 1
            for ref in refs:
                detail = {"column": ref["column"]}
                if ref["book_title"] is not None:
                    detail["book_title"] = ref["book_title"]
                env_names = ref.get("env_names")
                if isinstance(env_names, list) and env_names:
                    # Environment variable names are not secret values.
                    kept = [item for item in env_names if isinstance(item, str)]
                    if kept:
                        detail["env_names"] = kept
                if ref.get("created_sheet") is True:
                    detail["created_sheet"] = True
                book = ref["book"]
                invalid_id = bool(book) and not _is_real_id(book) and not redact.is_book_pseudonym(book)
                if invalid_id:
                    detail["invalid_id"] = True
                resolved = bool(ref["resolved"]) and (not invalid_id)
                entries.append(
                    _entry(
                        "python",
                        name,
                        ref["line"],
                        ref["method"],
                        ref["operation"],
                        book,
                        ref["tab"],
                        ref["range"],
                        resolved,
                        f"Python {name}:{ref['line']} {ref['method']}",
                        detail=detail,
                        source_id=source_id,
                    )
                )

    for (position, name, oid), size in zip(candidates, sizes):
        if scanned >= MAX_PY_FILES:
            indexed_excluded.append((position, {"path": name, "reason": "ファイル数が上限を超えています．"}))
            continue
        if size is None:
            raise ValueError(_GIT_UNREADABLE)
        if size > MAX_FILE_BYTES:
            indexed_excluded.append((position, {"path": name, "reason": "大きすぎます．"}))
            continue
        if pending and (len(pending) >= _MAX_BATCH_FILES or pending_bytes + size > _MAX_BATCH_BYTES):
            flush_pending()
            if scanned >= MAX_PY_FILES:
                indexed_excluded.append((position, {"path": name, "reason": "ファイル数が上限を超えています．"}))
                continue
        pending.append((position, name, oid, size))
        pending_bytes += size
        if (
            len(pending) >= _MAX_BATCH_FILES
            or pending_bytes >= _MAX_BATCH_BYTES
            or len(pending) >= MAX_PY_FILES - scanned
        ):
            flush_pending()
    flush_pending()
    excluded = [item for _pos, item in sorted(indexed_excluded)]
    source = {
        "kind": "python-repo",
        "source_id": source_id,
        "name": Path(top).name,
        "commit": commit,
        "files_scanned": scanned,
        "excluded_files": excluded,
    }
    return source, entries


# A GAS manifest aggregates every shared file and its references, so a
# per-file byte limit would reject a valid maximal generation. The manifest
# gets its own bound instead: large enough for that aggregate, while still
# refusing an absurd single JSON document before it is read.
MAX_MANIFEST_BYTES = 200_000_000

from bisect import bisect_left, bisect_right

from .cell_selection import split_cell


def _column_intervals(ranges):
    """Index recorded ranges by column for membership tests.

    ``structure.ranges`` emits one interval per run in a single column, so
    parsing each range once here keeps cell tests from re-parsing every
    range. A range spanning several columns contributes its row interval
    to each spanned column; individual cells are never enumerated.
    Returns ``{column: (starts, ends)}`` with merged intervals per column.
    """
    by_column = {}
    for item in ranges:
        if not isinstance(item, str):
            continue
        parts = item.rsplit("!", 1)[-1].strip().upper().split(":")
        if len(parts) not in (1, 2):
            continue
        try:
            first_row, first_col = split_cell(parts[0].strip())
            last_row, last_col = split_cell(parts[-1].strip())
        except ValueError:
            continue
        row_lo, row_hi = min(first_row, last_row), max(first_row, last_row)
        for column in range(min(first_col, last_col), max(first_col, last_col) + 1):
            by_column.setdefault(column, []).append((row_lo, row_hi))
    return _merge_by_column(by_column)


def _merge_by_column(by_column):
    """Merged ``{column: (starts, ends)}`` from per-column row intervals."""
    indexed = {}
    for column, intervals in by_column.items():
        intervals.sort()
        starts, ends = [], []
        for start, end in intervals:
            if starts and start <= ends[-1] + 1:
                ends[-1] = max(ends[-1], end)
            else:
                starts.append(start)
                ends.append(end)
        indexed[column] = (starts, ends)
    return indexed


def _merge_coverages(coverages):
    """Union of column indexes whose ranges were already parsed once."""
    by_column = {}
    for coverage in coverages:
        for column, (starts, ends) in coverage.items():
            by_column.setdefault(column, []).extend(zip(starts, ends))
    return _merge_by_column(by_column)


def _cell_coord(cell):
    """``(row, column)`` of an A1 cell string, or ``None`` when it does not parse."""
    if not isinstance(cell, str):
        return None
    try:
        return split_cell(cell.rsplit("!", 1)[-1].strip().upper())
    except ValueError:
        return None


def _coord_in_column_intervals(indexed, row, column) -> bool:
    starts_ends = indexed.get(column)
    if starts_ends is None:
        return False
    starts, ends = starts_ends
    pos = bisect_right(starts, row) - 1
    return pos >= 0 and row <= ends[pos]


def _in_column_intervals(indexed, cell) -> bool:
    """Whether one A1 cell lies in the indexed column intervals."""
    coord = _cell_coord(cell)
    return coord is not None and _coord_in_column_intervals(indexed, coord[0], coord[1])


def _range_target(raw, sheet_ids):
    """(sheet, coordinate text, range usable) for a recorded range (A1 text or a GridRange dict).

    The tab and the coordinates stay in separate fields: a whole-sheet range
    yields coordinate text ``None`` with ``usable`` true, while an empty,
    invalid or A1-open GridRange dict yields ``None`` with ``usable`` false
    so the caller can retain the raw range as evidence instead of recording
    a guessed cell such as ``A1``.
    """
    if isinstance(raw, dict):
        sid = raw.get("sheetId", 0)
        sheet = sheet_ids.get(sid) if isinstance(sid, int) and not isinstance(sid, bool) else None
        coords = compact.grid_range_coords(raw)
        text = compact.grid_range_coordinates(raw)
        usable = coords is not None and (text is not None or coords == (0, None, 0, None))
        return sheet, text, usable
    if not isinstance(raw, str) or not raw:
        return None, None, True
    if "!" in raw:
        prefix, _sep, coord = raw.rpartition("!")
        parsed = syntax.parse_sheet_prefix(prefix + "!")
        sheet = parsed[0] if parsed else prefix.strip("'").replace("''", "'")
        return sheet or None, coord or None, True
    name = unquote_sheet(raw)
    if name is not None:
        return name or None, None, True
    return raw, None, True


def _structure_sheet_entries(source_id, book_id, sheet, sheet_ids):
    entries = []
    name = sheet.get("name") if isinstance(sheet.get("name"), str) else None
    origin = {"origin_spreadsheet": book_id, "origin_sheet": name}

    def ranges_of(item):
        return _strings(item.get("ranges")) if isinstance(item, dict) else []

    issues_by_cell = {}
    for issue in (
        sheet.get("formula_analysis_issues", []) if isinstance(sheet.get("formula_analysis_issues"), list) else []
    ):
        if isinstance(issue, dict) and isinstance(issue.get("cell"), str):
            issues_by_cell.setdefault(issue["cell"], issue)
    unresolved_import_entries = []
    unresolved_import_coverages = []

    for dep in sheet.get("dependencies", []) if isinstance(sheet.get("dependencies"), list) else []:
        if not isinstance(dep, dict):
            continue
        ref = dep.get("reference")
        detail = {"category": "reference", "ranges": ranges_of(dep), **origin}
        if isinstance(ref, str):
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "formula",
                    "reference",
                    book_id,
                    ref,
                    None,
                    not _is_unconfirmed_sheet(ref),
                    f"構造 {name} の数式参照 {ref}",
                    detail=detail,
                    source_id=source_id,
                )
            )
        elif isinstance(ref, dict):
            target_id = ref.get("spreadsheet_id") if isinstance(ref.get("spreadsheet_id"), str) else None
            detail["category"] = "import"
            resolved = _id_resolved(target_id, ref.get("resolved"))
            import_entry = _entry(
                "structure",
                source_id,
                None,
                "IMPORTRANGE",
                "reference",
                target_id,
                None,
                None,
                resolved,
                f"構造 {name} のIMPORTRANGE参照",
                detail=detail,
                source_id=source_id,
            )
            entries.append(import_entry)
            if not resolved:
                # Parse this import's ranges once; the combined coverage
                # below merges these indexes instead of re-parsing them.
                unresolved_import_entries.append(import_entry)
                unresolved_import_coverages.append(_column_intervals(detail["ranges"]))
    # Generated dynamic_references are cell strings only (limited output drops
    # anything else), so no dictionary form is read here. A cell already
    # covered by an unresolved IMPORTRANGE row keeps only that row for the
    # import cause alone; a Dynamic issue naming another cause (for example
    # INDIRECT combined with a concatenated IMPORTRANGE) keeps this row too,
    # with the issue's warnings attached so no cause is lost when the
    # formula-issue row below is deduplicated away.
    import_coverage = _merge_coverages(unresolved_import_coverages)
    emitted_dynamic = set()
    dropped_dynamic_warnings = {}
    for dynamic in sheet.get("dynamic_references", []) if isinstance(sheet.get("dynamic_references"), list) else []:
        if isinstance(dynamic, str):
            issue = issues_by_cell.get(dynamic)
            dynamic_issue = (
                issue
                if isinstance(issue, dict)
                and issue.get("resolution") == "Dynamic"
                and issue.get("unparsed") is not True
                else None
            )
            warnings = _strings(dynamic_issue.get("warnings")) if dynamic_issue else []
            multiple = dynamic_issue is not None and any(warning != "IMPORTRANGE" for warning in warnings)
            coord = _cell_coord(dynamic)
            if coord is not None and _coord_in_column_intervals(import_coverage, coord[0], coord[1]) and not multiple:
                # The import row below absorbs this cell; keep its
                # IMPORTRANGE warning there instead of losing it with the row.
                source_issue = dynamic_issue or (issue if isinstance(issue, dict) else None)
                kept = [
                    warning
                    for warning in (_strings(source_issue.get("warnings")) if source_issue else [])
                    if warning == "IMPORTRANGE"
                ]
                if kept:
                    dropped_dynamic_warnings[dynamic] = (coord, kept)
                continue
            detail = {"category": "dynamic", **origin}
            if dynamic_issue is not None:
                detail["warnings"] = warnings
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "dynamic",
                    "reference",
                    book_id,
                    name,
                    dynamic,
                    False,
                    f"構造 {name} の動的参照 {dynamic}",
                    detail=detail,
                    source_id=source_id,
                )
            )
            emitted_dynamic.add(dynamic)
    # Attach warnings absorbed from deduplicated dynamic cells to the import
    # row covering them, so the row keeps both the cell ranges and the cause.
    # Absorbed cells are grouped by column once, reusing the coordinates
    # parsed in the loop above; each import row then bisects only the
    # columns it spans instead of rescanning and re-parsing every cell.
    dropped_by_column = {}
    for coord, cell_warnings in dropped_dynamic_warnings.values():
        dropped_by_column.setdefault(coord[1], []).append((coord[0], cell_warnings))
    for column, cells in dropped_by_column.items():
        cells.sort(key=lambda cell: cell[0])
        dropped_by_column[column] = ([row for row, _warnings in cells], [warnings for _row, warnings in cells])
    for import_entry, coverage in zip(unresolved_import_entries, unresolved_import_coverages):
        attached = set()
        for column, (starts, ends) in coverage.items():
            grouped = dropped_by_column.get(column)
            if grouped is None:
                continue
            rows, warnings_by_row = grouped
            for start, end in zip(starts, ends):
                for cell_warnings in warnings_by_row[bisect_left(rows, start) : bisect_right(rows, end)]:
                    attached.update(cell_warnings)
        if attached:
            import_entry["detail"]["warnings"] = sorted(attached)
    for issue in (
        sheet.get("formula_analysis_issues", []) if isinstance(sheet.get("formula_analysis_issues"), list) else []
    ):
        if not isinstance(issue, dict):
            continue
        if issue.get("resolution") == "Resolved" and issue.get("unparsed") is not True:
            continue
        cell = issue.get("cell") if isinstance(issue.get("cell"), str) else None
        # A Dynamic issue whose cause is already recorded (a dynamic row
        # carrying its warnings, or the import row alone for an
        # IMPORTRANGE-only cause) is the same cause again. Other
        # resolutions (and unparsed formulas) keep their own row.
        if (
            cell
            and issue.get("resolution") == "Dynamic"
            and issue.get("unparsed") is not True
            and (
                cell in emitted_dynamic
                or (
                    _in_column_intervals(import_coverage, cell)
                    and all(warning == "IMPORTRANGE" for warning in _strings(issue.get("warnings")))
                )
            )
        ):
            continue
        detail = {
            "category": "formula-issue",
            "unparsed": issue.get("unparsed") is True,
            "warnings": _strings(issue.get("warnings")),
            **origin,
        }
        if isinstance(issue.get("resolution"), str):
            detail["resolution"] = issue["resolution"]
        entries.append(
            _entry(
                "structure",
                source_id,
                None,
                "formula",
                "reference",
                book_id,
                name,
                cell,
                False,
                f"構造 {name}!{cell} の数式を確認できません" if cell else f"構造 {name} の数式を確認できません",
                detail=detail,
                source_id=source_id,
            )
        )
    for setting in sheet.get("setting_dependencies", []) if isinstance(sheet.get("setting_dependencies"), list) else []:
        if not isinstance(setting, dict) or not isinstance(setting.get("dependencies"), dict):
            continue
        deps = setting["dependencies"]
        detail = {"category": "setting", "location": setting.get("location"), **origin}
        for target_name in _strings(deps.get("sheets")):
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "setting",
                    "reference",
                    book_id,
                    target_name,
                    None,
                    not _is_unconfirmed_sheet(target_name),
                    f"構造 {name} の設定内参照 {target_name}",
                    detail=dict(detail),
                    source_id=source_id,
                )
            )
        for imported in deps.get("imports", []) if isinstance(deps.get("imports"), list) else []:
            if not isinstance(imported, dict):
                continue
            target_id = imported.get("spreadsheet_id") if isinstance(imported.get("spreadsheet_id"), str) else None
            import_detail = {**detail, "category": "setting-import"}
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "IMPORTRANGE",
                    "reference",
                    target_id,
                    None,
                    None,
                    _id_resolved(target_id, imported.get("resolved")),
                    f"構造 {name} の設定内IMPORTRANGE参照",
                    detail=import_detail,
                    source_id=source_id,
                )
            )
        resolution = deps.get("resolution") if isinstance(deps.get("resolution"), str) else None
        if deps.get("dynamic") or deps.get("unparsed") or (resolution is not None and resolution != "Resolved"):
            issue_detail = {
                **detail,
                "category": "setting-issue",
                "dynamic": bool(deps.get("dynamic")),
                "unparsed": bool(deps.get("unparsed")),
            }
            if resolution is not None:
                issue_detail["resolution"] = resolution
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "setting",
                    "reference",
                    book_id,
                    name,
                    None,
                    False,
                    f"構造 {name} の設定内参照を確認できません",
                    detail=issue_detail,
                    source_id=source_id,
                )
            )
    for pivot_item in sheet.get("pivot_tables", []) if isinstance(sheet.get("pivot_tables"), list) else []:
        if not isinstance(pivot_item, dict):
            continue
        pivot_cell = pivot_item.get("cell") if isinstance(pivot_item.get("cell"), str) else None
        source = pivot_item.get("source") if isinstance(pivot_item.get("source"), dict) else None
        pivot_detail = {"category": "pivot", "cell": pivot_cell, **origin}
        if pivot_item.get("unsupported") is True or source is None:
            pivot_detail["unsupported"] = True
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "pivot",
                    "reference",
                    book_id,
                    name,
                    pivot_cell,
                    False,
                    f"構造 {name}!{pivot_cell} のピボットの元範囲を確認できません"
                    if pivot_cell
                    else f"構造 {name} のピボットの元範囲を確認できません",
                    detail=pivot_detail,
                    source_id=source_id,
                )
            )
            continue
        target_sheet, range_text, usable = _range_target(source, sheet_ids)
        whole_sheet = usable and not range_text
        if range_text:
            pivot_detail["ranges"] = [range_text]
        if target_sheet is None or not usable:
            # Empty, invalid or A1-open source range, or a range whose tab
            # could not be resolved: keep the raw GridRange as evidence
            # instead of letting the range look like a point cell, and so
            # an unidentified sheetId is not lost with the tab name.
            pivot_detail["grid_range"] = dict(source)
        range_label = range_text or ("シート全体" if whole_sheet else "?")
        entries.append(
            _entry(
                "structure",
                source_id,
                None,
                "pivot",
                "reference",
                book_id,
                target_sheet,
                range_text,
                target_sheet is not None and usable,
                f"構造 {name}!{pivot_cell} のピボットの元範囲 {range_label}"
                if pivot_cell
                else f"構造 {name} のピボットの元範囲",
                detail=pivot_detail,
                source_id=source_id,
            )
        )
    for chart in sheet.get("charts", []) if isinstance(sheet.get("charts"), list) else []:
        if not isinstance(chart, dict):
            continue
        for source in chart.get("sources", []) if isinstance(chart.get("sources"), list) else []:
            target_sheet, range_text, usable = _range_target(source, sheet_ids)
            chart_detail = {"category": "chart", "chart_id": chart.get("chart_id"), **origin}
            if range_text:
                chart_detail["ranges"] = [range_text]
            if isinstance(source, dict) and (target_sheet is None or not usable):
                chart_detail["grid_range"] = dict(source)
            label = f"{target_sheet or '?'}!{range_text}" if range_text else target_sheet or "?"
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "chart",
                    "reference",
                    book_id,
                    target_sheet,
                    range_text,
                    target_sheet is not None and usable and not _is_unconfirmed_sheet(target_sheet),
                    f"構造 {name} のグラフの参照範囲 {label}",
                    detail=chart_detail,
                    source_id=source_id,
                )
            )
    return entries


def load_structure(given, source_id=None):
    """(source info, entries, {spreadsheet: inventory}, {spreadsheet keys})."""
    if source_id is None:
        source_id = "structure:1"
    path = Path(given)
    if gas_mod._is_link(path):
        raise ValueError("リンク先は指定できません．実ファイルを指定してください．")
    document = review_output.load(path)
    # Only report.unknown is used below; listing sheet text and parsing
    # every formula would dominate formulas-heavy inputs.
    report = review_output.collect(document, unknown_only=True)
    entries, inventory, keys = [], {}, set()
    seen_books = set()
    for book in document.get("spreadsheets", []):
        if not isinstance(book, dict):
            continue
        book_id = book.get("spreadsheet_id") if isinstance(book.get("spreadsheet_id"), str) else None
        if book_id:
            if book_id in seen_books:
                raise ValueError("同じブックの構造が重複しています．1つの構造だけを指定してください．")
            seen_books.add(book_id)
            keys.add(book_id)
        names = set()
        sheets = book.get("sheets") if isinstance(book.get("sheets"), list) else []
        sheet_ids = {}
        for sheet in sheets:
            if isinstance(sheet, dict) and isinstance(sheet.get("name"), str):
                sid = sheet.get("sheet_id")
                if isinstance(sid, int) and not isinstance(sid, bool):
                    sheet_ids.setdefault(sid, sheet["name"])
        overview_names = set()
        for item in book.get("overview", []) if isinstance(book.get("overview"), list) else []:
            if isinstance(item, dict) and isinstance(item.get("sheet"), str):
                overview_names.add(item["sheet"])
                sid = item.get("sheet_id")
                if isinstance(sid, int) and not isinstance(sid, bool):
                    sheet_ids.setdefault(sid, item["sheet"])
        for sheet in sheets:
            if not isinstance(sheet, dict):
                continue
            if isinstance(sheet.get("name"), str):
                names.add(sheet["name"])
            entries.extend(_structure_sheet_entries(source_id, book_id, sheet, sheet_ids))
        named_names = set()
        for named in book.get("named_ranges", []) if isinstance(book.get("named_ranges"), list) else []:
            if not isinstance(named, dict):
                continue
            named_name = named.get("name") if isinstance(named.get("name"), str) else None
            if named_name:
                named_names.add(named_name)
            raw_range = named.get("range")
            target_sheet, range_text, range_usable = _range_target(raw_range, sheet_ids)
            named_detail = {
                "category": "named-range",
                "name": named_name,
                "origin_spreadsheet": book_id,
                "origin_sheet": None,
            }
            if isinstance(raw_range, str):
                named_detail["ranges"] = [raw_range]
            elif isinstance(raw_range, dict) and (not range_usable or target_sheet is None):
                # Keep the raw GridRange when it is not usable, and also
                # when its tab cannot be resolved, so an unidentified
                # sheetId (for example a whole-sheet {"sheetId": 9}) is
                # not lost with the tab name.
                named_detail["grid_range"] = dict(raw_range)
            entries.append(
                _entry(
                    "structure",
                    source_id,
                    None,
                    "named-range",
                    "reference",
                    book_id,
                    target_sheet,
                    range_text,
                    target_sheet is not None and range_usable and not _is_unconfirmed_sheet(target_sheet),
                    f"構造 名前付き範囲 {named_name or '?'} の参照 {raw_range if isinstance(raw_range, str) else '?'}",
                    detail=named_detail,
                    source_id=source_id,
                )
            )
        if book_id:
            # The overview lists every tab even when a partial result omits
            # some sheets, so it belongs to the inventory either way.
            names.update(overview_names)
            disclosure = document.get("disclosure")
            inventory[book_id] = {
                "disclosure": disclosure,
                "book_id": book_id,
                "real_names": disclosure == "full"
                or (disclosure is None and not _labels_look_masked(book_id, names, named_names)),
                "sheets": names,
                "named_ranges": named_names,
            }
    for ident in _strings(document.get("unfollowed_import_ids")):
        entries.append(
            _entry(
                "structure",
                source_id,
                None,
                "IMPORTRANGE",
                "reference",
                ident,
                None,
                None,
                _id_resolved(ident, True),
                "たどっていないIMPORTRANGE参照先",
                detail={"category": "unfollowed"},
                source_id=source_id,
            )
        )
    for failed in document.get("failed_imports", []) if isinstance(document.get("failed_imports"), list) else []:
        if not isinstance(failed, dict):
            continue
        ident = failed.get("spreadsheet_id") if isinstance(failed.get("spreadsheet_id"), str) else None
        entries.append(
            _entry(
                "structure",
                source_id,
                None,
                "IMPORTRANGE",
                "reference",
                ident,
                None,
                None,
                _id_resolved(ident, True),
                "取得に失敗したIMPORTRANGE参照先",
                detail={"category": "failed"},
                source_id=source_id,
            )
        )
    source = {
        "kind": "structure",
        "source_id": source_id,
        "name": Path(given).name,
        "disclosure": document.get("disclosure") if isinstance(document.get("disclosure"), str) else None,
        "extracted_at_utc": document.get("extracted_at_utc")
        if isinstance(document.get("extracted_at_utc"), str)
        else None,
        "spreadsheets": sorted(keys),
        "unknown_items": report.unknown,
    }
    return source, entries, inventory, keys


def load_gas_manifest(given, source_id=None):
    """(source info, entries) for a shared GAS manifest next to its files.

    Reuses the GAS generation limits and checks: file count and per-file
    size (``gas.MAX_FILES`` / ``gas_redact.LIMIT``), duplicate/colliding
    relative names (``gas.validate_relative_names``), and a link check on
    every parent folder (``projects.direct``, as in ``gas._verify_tree``).
    The manifest itself is bounded by ``MAX_MANIFEST_BYTES`` below, not by
    the per-file limit, because it aggregates all files and references.
    """
    if source_id is None:
        source_id = "gas-manifest:1"
    path = Path(given)
    if gas_mod._is_link(path):
        raise ValueError("リンク先は指定できません．実ファイルを指定してください．")
    if not path.is_file():
        raise ValueError("GAS manifestのファイルがありません．")
    if path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError("ファイルが大きすぎます．")
    try:
        document = json.loads(path.read_bytes().decode("utf-8-sig"))
    except OSError, UnicodeDecodeError, json.JSONDecodeError:
        raise ValueError("GAS manifestをJSONとして読めません．") from None
    if not isinstance(document, dict) or document.get("format") != "spsheet-gas-v1":
        raise ValueError("spsheetのGAS manifestではありません．")
    files, refs = document.get("files"), document.get("references")
    if not isinstance(files, list) or not files or not isinstance(refs, list):
        raise ValueError("GAS manifestの形式を確認してください．")
    if len(files) > gas_mod.MAX_FILES:
        raise ValueError("GAS manifestのファイル数が上限を超えています．")
    digests = {}
    for item in files:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("sha256"), str)
        ):
            raise ValueError("GAS manifestのファイル一覧を確認してください．")
        if _COMMIT.fullmatch(item["sha256"]) is None or len(item["sha256"]) != 64:
            raise ValueError("GAS manifestのファイル一覧を確認してください．")
        if item["name"] in digests:
            raise ValueError("GAS manifestのファイル一覧に重複があります．")
        digests[item["name"]] = item["sha256"]
    gas_mod.validate_relative_names(list(digests))
    for name, digest in digests.items():
        parts = name.split("/")
        cursor = path.parent
        for part in parts[:-1]:
            cursor = cursor / part
            try:
                projects.direct(cursor)
            except ValueError:
                raise ValueError("共有ファイルへの親フォルダにリンクが含まれています．") from None
        target = path.parent.joinpath(*parts)
        if gas_mod._is_link(target) or not target.is_file():
            raise ValueError("共有ファイルとmanifestが一致しません．")
        if target.stat().st_size > gas_mod.gas_redact.LIMIT:
            raise ValueError("共有ファイルが大きすぎます．")
        data = target.read_bytes()
        if len(data) > gas_mod.gas_redact.LIMIT or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("共有ファイルとmanifestが一致しません．")
    entries = []
    for ref in refs:
        if not isinstance(ref, dict) or not isinstance(ref.get("file"), str) or ref["file"] not in digests:
            raise ValueError("GAS manifestのreferencesを確認してください．")
        line = ref.get("line") if isinstance(ref.get("line"), int) and not isinstance(ref.get("line"), bool) else None
        api = ref.get("api") if isinstance(ref.get("api"), str) else ""
        spreadsheet = ref.get("spreadsheet") if isinstance(ref.get("spreadsheet"), str) else None
        target = ref.get("target") if isinstance(ref.get("target"), str) else None
        target_kind = _GAS_TARGET_KINDS.get(api, "unknown")
        sheet = target if target_kind in ("sheet", "range") and target else None
        # The manifest's own ``resolved`` also requires the title to match
        # the pseudonym index at sharing time. The ledger's ``resolved``
        # means only that book and target are statically identified in the
        # manifest fields, so the claim is kept as separate evidence.
        book_known = _is_real_id(spreadsheet) or redact.is_book_pseudonym(spreadsheet)
        target_known = bool(target) and not _is_unconfirmed_sheet(target)
        identified = book_known and (target_known if target_kind in ("sheet", "range", "named") else True)
        entries.append(
            _entry(
                "gas",
                ref["file"],
                line,
                api,
                "reference",
                spreadsheet,
                sheet,
                None,
                identified,
                f"GAS {ref['file']}:{line or '?'} {api}",
                target=target,
                detail={"target_kind": target_kind, "manifest_resolved": ref.get("resolved") is True},
                source_id=source_id,
            )
        )
    source = {
        "kind": "gas-manifest",
        "source_id": source_id,
        "name": Path(given).name,
        "format": "spsheet-gas-v1",
        "binding": document.get("binding") if isinstance(document.get("binding"), str) else None,
        "spreadsheet": document.get("spreadsheet") if isinstance(document.get("spreadsheet"), str) else None,
        "files": len(digests),
        "internal_consistency": "verified",
    }
    return source, entries


def _labels_look_masked(book_id, sheets, named):
    """Whether labels carry the mask's generated keyed shapes (see redact)."""
    if redact.is_keyed_book_pseudonym(book_id):
        return True
    return any(redact.is_keyed_sheet_pseudonym(name) for name in sheets) or any(
        redact.is_keyed_named_range_pseudonym(name) for name in named
    )


def _inventory_real_names(info):
    """Whether an inventory's labels are real sheet/named-range names.

    Full disclosure holds real names, and so does a direct ``structure``
    result, which carries no ``disclosure`` field at all but still holds
    real names. Limited disclosure holds pseudonyms instead; an inventory
    whose book or labels carry the mask's generated keyed shapes is masked
    even when the field is absent, so its labels are never compared
    against real names. The flag is computed once when the inventory is
    built, so judging a reference never rescans every tab.
    """
    flag = info.get("real_names")
    if isinstance(flag, bool):
        return flag
    disclosure = info.get("disclosure")
    if disclosure == "full":
        return True
    if disclosure is not None:
        return False
    return not _labels_look_masked(info.get("book_id"), info.get("sheets") or set(), info.get("named_ranges") or set())


def _sheet_missing(inventory, spreadsheet, sheet):
    """Whether a referenced tab is absent from the inventoried book.

    Real-name inventories (full disclosure and direct results without a
    disclosure field) hold real names, so a real tab that happens to be
    shaped like ``シート1`` is compared as a name, never as a pseudonym.
    Masked inventories hold pseudonym labels (``シート_…``) and only those
    labels are compared; real names cannot be judged against them.
    Unconfirmed labels (``sheet_ref``/unresolved) are never judged missing.
    """
    if not spreadsheet or not sheet or _is_unconfirmed_sheet(sheet):
        return False
    info = inventory.get(spreadsheet)
    if info is None:
        return False
    if _inventory_real_names(info):
        return sheet not in info["sheets"]
    if redact.is_sheet_pseudonym(sheet):
        return sheet not in info["sheets"]
    return False


def _named_missing(inventory, spreadsheet, name):
    if not spreadsheet or not name or _is_unconfirmed_sheet(name):
        return False
    info = inventory.get(spreadsheet)
    if info is None:
        return False
    known = info.get("named_ranges") or set()
    if _inventory_real_names(info):
        return name not in known
    if redact.is_named_range_pseudonym(name):
        return name not in known
    return False


def _evidence(entry):
    if entry["kind"] == "structure":
        place = entry["sheet"] or "?"
        base = f"{place}!{entry['range']}" if entry["range"] else place
        origin = (entry.get("detail") or {}).get("origin_sheet")
        if origin and origin != place:
            return f"{origin} -> {base}"
        return base
    return f"{entry['file']}:{entry['line'] or '?'} {entry['api']}"


class _Proposer:
    """Ledger proposals, one entry kind at a time.

    The per-source methods only decide *what* to propose for their entries;
    deduplication, evidence collection and command wording stay common
    here, so the resulting proposals are exactly the ones the single loop
    produced before the split.
    """

    def __init__(self, structure_keys, inventory, project):
        self.proposals, self.index = [], {}
        self.structure_keys = structure_keys
        self.inventory = inventory
        self.project = project
        # A limited-disclosure book is keyed by pseudonym, so a real ID that is
        # absent from structure_keys may still be that same book. Never guess
        # the correspondence, never assert it missing, and never propose a
        # duplicate acquisition for it: report insufficient input instead.
        self.limited_inputs = any(
            info.get("disclosure") == "limited" or redact.is_book_pseudonym(key) for key, info in inventory.items()
        )

    def command_for(self, target, detail_reason=None):
        text = (
            f'uv run --locked --no-sync spsheet-read request structure {target} --project "{self.project or "案件名"}"'
        )
        if detail_reason:
            text += f' --request-detail --reason "{detail_reason}"'
        return text + " --result-format=json"

    def propose(self, kind, target, reason, command, entry):
        key = (kind, target, command, reason)
        evidence = _evidence(entry)
        if key in self.index:
            found = self.proposals[self.index[key]]
            found["evidence_count"] += 1
            if evidence not in found["evidence"] and len(found["evidence"]) < 5:
                found["evidence"].append(evidence)
            return
        self.index[key] = len(self.proposals)
        self.proposals.append(
            {
                "kind": kind,
                "target": target,
                "reason": reason,
                "command": command,
                "evidence_count": 1,
                "evidence": [evidence],
            }
        )

    def propose_structure(self, entry, target, reason):
        self.propose("request-structure", target, reason, self.command_for(target), entry)

    def propose_missing_sheet(self, entry):
        self.propose(
            "manual-check",
            entry["spreadsheet"],
            "参照するタブが構造の入力にありません．削除されたタブか別のブックかを人と確認してください．",
            None,
            entry,
        )

    def propose_book_not_included(self, entry, target, missing_reason):
        if self.limited_inputs:
            self.propose(
                "manual-check",
                target,
                "シート名や文字を伏せた構造だけでは実IDと照合できないため入力不足です．"
                "推測で対応付けず，実IDの構造を入力するか人と確認してください．",
                None,
                entry,
            )
        else:
            self.propose_structure(entry, target, missing_reason)

    def propose_pseudonym_book(self, entry, target):
        self.propose(
            "manual-check",
            target,
            "シート名や文字を伏せた構造の仮名のブックでは，実IDを特定できません．仮名では取得を依頼できないため，"
            "推測で対応付けず，入力不足として実IDの構造を入力するか人と確認してください．",
            None,
            entry,
        )

    def propose_unconfirmed_sheet(self, entry, reason):
        self.propose("manual-check", entry["spreadsheet"], reason, None, entry)

    def pseudonym_info(self, entry):
        """Inventory info for a pseudonym book.

        Keyed pseudonyms are project-stable, so any input's inventory may
        match. A real ID is never inferred from a pseudonym.
        """
        return self.inventory.get(entry["spreadsheet"])

    def run(self, entries):
        for entry in entries:
            if entry["kind"] == "python":
                self.python_entry(entry)
            elif entry["kind"] == "gas":
                self.gas_entry(entry)
            else:
                self.structure_entry(entry)
        return self.proposals

    def python_entry(self, entry):
        spreadsheet = entry["spreadsheet"]
        detail = entry.get("detail") or {}
        creating_sheet = entry["api"] in ("add_worksheet", "insert_sheet")
        created_sheet = detail.get("created_sheet") is True

        def propose_book_inclusion(check_sheet=True):
            # Book-level proposal, independent of the entry's own reason:
            # a creation or unresolved reference on a known real book
            # still needs it when no structure for the book was input.
            # A pseudonym book already in the input needs none (its tab
            # is judged by the sheet check when comparable).
            if _is_real_id(spreadsheet) and spreadsheet not in self.structure_keys:
                self.propose_book_not_included(
                    entry,
                    spreadsheet,
                    "Pythonから参照するブックの構造が入力にありません．"
                    "必要なら既存の依頼で構造を取得してから依存関係の一覧を作り直してください．",
                )
            elif redact.is_book_pseudonym(spreadsheet):
                if self.pseudonym_info(entry) is None:
                    self.propose_pseudonym_book(entry, spreadsheet)
                elif check_sheet and _sheet_missing(self.inventory, spreadsheet, entry["sheet"]):
                    self.propose_missing_sheet(entry)
            elif check_sheet and _sheet_missing(self.inventory, spreadsheet, entry["sheet"]):
                self.propose_missing_sheet(entry)

        if spreadsheet is None:
            if entry["api"] == "open" and detail.get("book_title"):
                self.propose(
                    "manual-check",
                    None,
                    f"ブックをタイトル「{detail['book_title']}」で開く参照です．"
                    "タイトルからはIDを特定できないため，推測で対応付けず，"
                    "対象ブックを人と確認してください．",
                    None,
                    entry,
                )
            elif creating_sheet:
                reason = (
                    "新規タブを作成する参照ですが，ブックが特定できていません．"
                    "作成するタブとブックの出所を人と確認してください．"
                )
                env_names = detail.get("env_names")
                if env_names:
                    reason += f"使われている環境変数名: {', '.join(env_names)}．"
                self.propose("manual-check", None, reason, None, entry)
            else:
                reason = (
                    "IDが設定や引数から決まり，静的には特定できません．認証情報は読まず，"
                    "値の出所を人と確認して対象を特定してから依存関係の一覧を作り直してください．"
                )
                env_names = detail.get("env_names")
                if env_names:
                    reason += f"使われている環境変数名: {', '.join(env_names)}．"
                self.propose("manual-check", None, reason, None, entry)
        elif detail.get("invalid_id"):
            self.propose(
                "manual-check",
                spreadsheet,
                "IDの形式を確認できません．短い文字列や仮名を実IDとして扱わず，値の出所を人と確認してください．",
                None,
                entry,
            )
        elif creating_sheet:
            # add_worksheet/insert_sheet create the tab, so its absence
            # from a structure input is expected, not a missing tab.
            self.propose(
                "manual-check",
                spreadsheet,
                f"{entry['api']}で新規タブを作成する参照です．既存タブの欠落ではないため，"
                "作成するタブを人と確認してください．",
                None,
                entry,
            )
            propose_book_inclusion(check_sheet=False)
        elif created_sheet:
            # A reference to a tab created just before (created_sheet)
            # likewise targets a tab no structure input can hold yet.
            self.propose(
                "manual-check",
                spreadsheet,
                f"{entry['api']}で作成したタブへの参照です．既存タブの欠落ではないため，"
                "作成したタブを人と確認してください．",
                None,
                entry,
            )
            propose_book_inclusion(check_sheet=False)
        else:
            # A keyed pseudonym book (and tab) already matched in the
            # input is identified: the generic unresolved reason and the
            # pseudonym proposal do not apply. A matched book whose tab
            # is absent gets the missing-tab proposal instead.
            pseudonym_matched = (
                redact.is_book_pseudonym(spreadsheet)
                and self.pseudonym_info(entry) is not None
                and not _sheet_missing(self.inventory, spreadsheet, entry["sheet"])
                and (
                    entry["sheet"] is not None
                    or entry["api"]
                    in ("open_by_key", "open_by_id", "open_by_url", "openById", "openByUrl", "open", "create")
                )
            )
            pseudonym_sheet_missing = redact.is_book_pseudonym(spreadsheet) and _sheet_missing(
                self.inventory, spreadsheet, entry["sheet"]
            )
            if not entry["resolved"] and not pseudonym_matched and not pseudonym_sheet_missing:
                if entry["api"] == "get_worksheet":
                    reason = (
                        "タブをインデックスで選択する参照です．依存関係の一覧ではタブ名を"
                        "特定できないため，そのインデックスがどのタブか人と確認してください．"
                    )
                elif entry["api"] == "get_worksheet_by_id":
                    reason = (
                        "タブをタブIDで選択する参照です．依存関係の一覧ではタブ名を"
                        "特定できないため，そのタブIDがどのタブか人と確認してください．"
                    )
                elif (
                    entry["api"] in ("batchGet", "batch_get", "batchClear", "batchUpdate", "batch_update")
                    or (entry["sheet"] is not None and entry["range"] is None)
                    or (
                        entry["sheet"] is None
                        and entry["range"] is None
                        and entry["api"] in ("get", "update", "append", "clear")
                    )
                ):
                    # values()/spreadsheets() API calls carry no tab, so a
                    # dynamic range leaves sheet and range both None; a
                    # worksheet call with a dynamic tab but a literal
                    # range keeps that range and stays a tab reason.
                    # Worksheet-only names (append_row, update_cell, ...)
                    # are excluded so their dynamic tabs keep the tab reason.
                    reason = (
                        "ブックは特定できましたが，範囲が動的に決まるため参照先の範囲を"
                        "特定できていません．範囲の出所を人と確認してください．"
                    )
                else:
                    reason = (
                        "ブックは特定できましたが，タブ名が動的に決まるため参照先のタブを"
                        "特定できていません．タブ名の出所を人と確認してください．"
                    )
                self.propose("manual-check", spreadsheet, reason, None, entry)
            propose_book_inclusion()

    def gas_entry(self, entry):
        spreadsheet = entry["spreadsheet"]
        detail = entry.get("detail") or {}
        target_kind = detail.get("target_kind")
        if entry["api"] == "setName":
            self.propose(
                "manual-check",
                spreadsheet,
                "タブ名を変更するsetNameの参照です．既存タブの欠落ではないため，変更後の名前を人と確認してください．",
                None,
                entry,
            )
        elif entry["api"] == "insertSheet":
            self.propose(
                "manual-check",
                spreadsheet,
                "新規タブを作成するinsertSheetの参照です．既存タブの欠落ではないため，"
                "作成するタブを人と確認してください．",
                None,
                entry,
            )
        elif target_kind == "named" and _named_missing(self.inventory, spreadsheet, entry.get("target")):
            self.propose(
                "manual-check",
                spreadsheet,
                "参照する名前付き範囲が構造の入力にありません．削除された名前か別のブックかを人と確認してください．",
                None,
                entry,
            )
        elif target_kind in ("sheet", "range") and _sheet_missing(self.inventory, spreadsheet, entry["sheet"]):
            self.propose_missing_sheet(entry)
        elif not entry["resolved"]:
            if target_kind == "file" and entry["api"] in ("getFileById", "getFolderById"):
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "Driveファイルへの参照です．スプレッドシートのタブとは同一視せず，"
                    "対象ファイルを人と確認してください．",
                    None,
                    entry,
                )
            elif target_kind == "named":
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "GASの名前付き範囲の参照先が特定できていません．同名のタブと同一視せず，"
                    "バインド先と定数の定義を人と確認してください．",
                    None,
                    entry,
                )
            elif target_kind in ("sheet", "range") and _is_unconfirmed_sheet(entry.get("target")):
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "GASのタブ名がmanifestでは未確認の表記になっています．同名のタブと同一視せず，"
                    "バインド先と定数の定義を人と確認してください．",
                    None,
                    entry,
                )
            else:
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "GASの参照先が特定できていません．同名のタブと同一視せず，"
                    "バインド先と定数の定義を人と確認してください．",
                    None,
                    entry,
                )
        # Book inclusion is independent of the checks above: insertSheet
        # and unresolved targets on a known real book still need their
        # book proposal when no structure for it was input. A pseudonym
        # book already in the input (its target judged above) needs none.
        if _is_real_id(spreadsheet) and spreadsheet not in self.structure_keys:
            self.propose_book_not_included(
                entry,
                spreadsheet,
                "GASから参照するブックの構造が入力にありません．"
                "必要なら既存の依頼で構造を取得してから依存関係の一覧を作り直してください．",
            )
        elif redact.is_book_pseudonym(spreadsheet) and self.pseudonym_info(entry) is None:
            self.propose_pseudonym_book(entry, spreadsheet)

    def structure_entry(self, entry):
        spreadsheet = entry["spreadsheet"]
        detail = entry.get("detail") or {}
        category = detail.get("category")
        if category == "formula-issue":
            if detail.get("unparsed"):
                if _is_real_id(spreadsheet):
                    self.propose(
                        "request-structure-detail",
                        spreadsheet,
                        "解析できなかった数式があります．必要なら今回だけシート名や文字も共有するよう依頼し，依存関係の一覧を作り直してください．",
                        self.command_for(spreadsheet, "依存関係の一覧で解析できなかった数式を確認するため"),
                        entry,
                    )
                else:
                    self.propose(
                        "manual-check",
                        spreadsheet,
                        "解析できなかった数式があります．対象範囲を特定できていないため，"
                        "シート名や文字も共有するかどうかも含めて人と確認してください．",
                        None,
                        entry,
                    )
            elif detail.get("resolution") == "Ambiguous":
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "参照先が複数候補で確定できないセルがあります．候補を同一視せず，"
                    "対象セルと警告を人と確認してください．",
                    None,
                    entry,
                )
            else:
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "参照先を特定できない数式があります．対象セルと警告を人と確認してください．",
                    None,
                    entry,
                )
        elif category == "dynamic":
            self.propose(
                "manual-check",
                spreadsheet,
                "動的参照があります．値を確かめる必要がある場合だけ，対象範囲を決めて既存の依頼でAIに渡してください．",
                None,
                entry,
            )
        elif category in {"reference", "setting"}:
            if _is_unconfirmed_sheet(entry["sheet"]):
                self.propose_unconfirmed_sheet(
                    entry, "参照先のタブを特定できません（sheet_refなど）．元の資料と対象タブを人と確認してください．"
                )
            elif _sheet_missing(self.inventory, spreadsheet, entry["sheet"]):
                self.propose_missing_sheet(entry)
        elif category == "named-range":
            if entry["sheet"] is None or _is_unconfirmed_sheet(entry["sheet"]):
                self.propose_unconfirmed_sheet(
                    entry, "名前付き範囲の参照先タブを特定できません．元の構造を確認してください．"
                )
            elif _sheet_missing(self.inventory, spreadsheet, entry["sheet"]):
                self.propose_missing_sheet(entry)
        elif category in {"pivot", "chart"}:
            source, holder = (
                ("ピボットテーブルの元範囲", "ピボット位置")
                if category == "pivot"
                else ("グラフの参照範囲", "グラフの位置")
            )
            if detail.get("unsupported") or entry["sheet"] is None:
                self.propose(
                    "manual-check",
                    spreadsheet,
                    f"{source}を特定できません．元の構造と{holder}を人と確認してください．",
                    None,
                    entry,
                )
            elif _is_unconfirmed_sheet(entry["sheet"]):
                self.propose_unconfirmed_sheet(entry, f"{source}のタブを特定できません．元の構造を確認してください．")
            elif _sheet_missing(self.inventory, spreadsheet, entry["sheet"]):
                self.propose_missing_sheet(entry)
        elif category in {"import", "setting-import", "unfollowed", "failed"}:
            # An IMPORTRANGE entry's ranges are the origin cells holding the
            # formula, not the target tab, so only the book can be matched.
            if redact.is_book_pseudonym(spreadsheet):
                if self.pseudonym_info(entry) is None:
                    self.propose_pseudonym_book(entry, spreadsheet)
            elif _is_real_id(spreadsheet) and spreadsheet not in self.structure_keys:
                reason = (
                    "取得に失敗した参照先です．再取得の可否を人と確認してください．"
                    if category == "failed"
                    else "参照先のブックの構造が入力にありません．必要なら既存の依頼で構造を取得してください．"
                )
                self.propose_book_not_included(entry, spreadsheet, reason)
            elif not entry["resolved"]:
                self.propose(
                    "manual-check",
                    spreadsheet,
                    "参照先のブックを特定できていません．仮名や伏せ字では依頼できないため，"
                    "対象を人と確認してください．",
                    None,
                    entry,
                )
        elif category == "setting-issue":
            self.propose(
                "manual-check",
                spreadsheet,
                "設定内の式の参照を確認できません．対象の設定と警告を人と確認してください．",
                None,
                entry,
            )


def _proposals(entries, structure_keys, inventory, project):
    return _Proposer(structure_keys, inventory, project).run(entries)


def build_ledger(sources, entries, structure_keys, inventory, project):
    proposals = _proposals(entries, structure_keys, inventory, project)
    return {
        "format": FORMAT,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "project": project,
        "sources": sources,
        "summary": {
            "dependencies": len(entries),
            "unresolved": sum(1 for entry in entries if not entry["resolved"]),
            "proposals": len(proposals),
        },
        "dependencies": entries,
        "proposals": proposals,
        "limits": LIMITS,
    }


def main(argv=None, prog=None) -> int:
    utf8_stdio()
    parser = argparse.ArgumentParser(
        prog=prog,
        description="指定したPythonリポジトリ・構造JSON・GAS manifestから依存関係の一覧をまとめます．"
        "Googleには接続せずPythonは実行しません．提案は実行せず，取得は既存の依頼で行います．",
    )
    parser.add_argument(
        "--python-repo",
        action="append",
        default=[],
        metavar="PATH",
        help="信頼するローカルGitクローン．HEADの追跡.pyだけを静的解析（複数可）",
    )
    parser.add_argument("--structure", action="append", default=[], metavar="PATH", help="共有済み構造JSON（複数可）")
    parser.add_argument(
        "--gas-manifest", action="append", default=[], metavar="PATH", help="照合済み共有GASのmanifest.json（複数可）"
    )
    parser.add_argument("--project", metavar="案件名", help="提案コマンドに使う案件名．案件の記録は読みません")
    parser.add_argument("-o", "--output", metavar="PATH", help="保存先（新規ファイルだけ）．省略時は標準出力")
    args = parser.parse_args(argv)
    if not (args.python_repo or args.structure or args.gas_manifest):
        parser.error("--python-repo，--structure，--gas-manifest のいずれかを指定してください")
    if args.project:
        try:
            projects.component(args.project)
        except ValueError as exc:
            print(f"依存関係の一覧を作成できません: {exc}", file=sys.stderr)
            return 2
    if args.output:
        # Refuse an existing or uncreatable destination before scanning any
        # source, so a bad path does not waste a whole ledger build. The
        # parent folder is not created: creating it here would leave empty
        # folders behind when a later input error aborts the build.
        output_path = Path(args.output)
        if output_path.is_symlink() or output_path.exists():
            print(
                "依存関係の一覧を作成できません: 保存先は既存のファイルです．新しい名前を指定してください．",
                file=sys.stderr,
            )
            return 2
        if not output_path.parent.is_dir():
            print("依存関係の一覧を作成できません: 保存先を作成できませんでした．", file=sys.stderr)
            return 2
    try:
        sources, entries, inventory, structure_keys = [], [], {}, set()
        counters = {}

        def next_source_id(kind):
            counters[kind] = counters.get(kind, 0) + 1
            return f"{kind}:{counters[kind]}"

        for repo in args.python_repo:
            source, found = read_python_repo(repo, next_source_id("python-repo"))
            sources.append(source)
            entries.extend(found)
        for given in args.structure:
            source, found, books, keys = load_structure(given, next_source_id("structure"))
            sources.append(source)
            entries.extend(found)
            for key, info in books.items():
                if key in inventory:
                    raise ValueError("同じブックの構造が複数指定されています．1つの構造だけを指定してください．")
                inventory[key] = info
            structure_keys.update(keys)
        for given in args.gas_manifest:
            source, found = load_gas_manifest(given, next_source_id("gas-manifest"))
            sources.append(source)
            entries.extend(found)
        ledger = build_ledger(sources, entries, structure_keys, inventory, args.project)
        text = json.dumps(ledger, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            try:
                projects.write_new(Path(args.output), text.encode("utf-8"))
            except FileExistsError:
                print(
                    "依存関係の一覧を作成できません: 保存先は既存のファイルです．新しい名前を指定してください．",
                    file=sys.stderr,
                )
                return 2
            except OSError:
                print("依存関係の一覧を作成できません: 保存先を作成できませんでした．", file=sys.stderr)
                return 2
            print(
                f"依存関係 {ledger['summary']['dependencies']} 件，"
                f"提案 {ledger['summary']['proposals']} 件を保存しました．"
            )
        else:
            sys.stdout.write(text)
    except ValueError as exc:
        print(f"依存関係の一覧を作成できません: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
