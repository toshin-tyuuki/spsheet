"""Tk-independent decisions, formatting and save-data helpers for the cell review screen.

Nothing here opens a window or touches Tk: the screen in ``review_cells``
supplies widgets and calls these functions with plain values and the
selection store.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from spsheet_core import json_bytes, projects

from .cell_args import SearchSuggestion, Suggestion
from .cell_args import result_columns as parse_result_columns
from .cell_search import match_candidates, value_matches
from .cell_search_panel import normalize_search_suggestions
from .cell_selection import (
    Candidate,
    SheetInfo,
    parse_range,
    proposal_keys,
    ranges_union_size,
    resolve_range,
    split_cell,
)


def one_line(text: str, limit: int) -> str:
    flat = re.sub(r"[\r\n\t]+", " ", str(text))
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def stored_text(candidate: Candidate) -> str:
    if not candidate.selectable:
        return "—"
    return json.dumps(candidate.value, ensure_ascii=False, allow_nan=False)


def filter_tails(candidates, groups) -> list[str]:
    """The part of each confirmation row's search text that never changes; the tab label does."""
    return [
        f" {c.cell} {stored_text(c)} {groups.get((c.sheet, *split_cell(c.cell))) or ''}".casefold() for c in candidates
    ]


def filtered_rows(candidates, groups, tails, sheet_labels, query: str, mode: str) -> list[int]:
    """Indices the confirmation screen lists. Display only: what is confirmed is always every candidate."""
    query = query.strip().casefold()
    kind = {"元の文字列（重複なし）": "string", "元の数値（重複なし）": "number"}.get(mode)
    matches: list[int] = []
    seen = set()
    for index, candidate in enumerate(candidates):
        group = groups.get((candidate.sheet, *split_cell(candidate.cell)))
        if (mode == "元の値のみ" and group) or (mode == "仮名化のみ" and not group):
            continue
        if kind and (group or candidate.value_type != kind or candidate.value in seen):
            continue
        if query and query not in sheet_labels.get(candidate.sheet, candidate.sheet).casefold() + tails[index]:
            continue
        if kind:
            seen.add(candidate.value)
        matches.append(index)
    return matches


def rows_to_append(shown: list, added, limit: int) -> list | None:
    """Rows to add below the listed first matches, or None when the listed rows themselves change.

    ``shown`` is the sorted head (at most ``limit``) of the matches before ``added`` arrived.
    """
    if not added:
        return []
    if shown and min(added) <= shown[-1]:
        return None
    return sorted(added)[: limit - len(shown)]


def write_payload(destination: str | Path, payload: dict) -> None:
    """Publish the approved JSON complete or not at all, refusing to overwrite an existing file."""
    projects.write_new(Path(destination), json_bytes(payload, indent=2, allow_nan=False) + b"\n")


def quoted(path: str | Path) -> str:
    """Quote a path as one literal argument for the platform's shell.

    Windows pastes into PowerShell, which also treats ‘ ’ ‚ ‛ as single quotes
    and escapes each by doubling; POSIX shells need ``'\\''``.
    """
    text = str(path)
    if os.name == "nt":
        return "'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", text) + "'"
    return "'" + text.replace("'", "'\\''") + "'"


def merged_path(saved: Path) -> Path:
    folder = saved.parent
    if folder.name == "reviewed" and folder.parent.parent == Path.cwd() / "projects":
        folder = folder.parent / "data"
    return folder / f"structure-{saved.name}"


def follow_up_command(spreadsheet_id: str, saved: Path, project: Path | None = None) -> str:
    result = merged_path(saved)
    if project:
        return (
            f"uv run --locked --no-sync spsheet-read structure {spreadsheet_id} "
            f"--project {quoted(project.name)} --reviewed-cells {quoted(saved.name)} "
            f"-o {quoted(result.name)}"
        )
    return (
        f"uv run --locked --no-sync spsheet-read structure {spreadsheet_id} "
        f"--reviewed-cells {quoted(saved)} -o {quoted(result)}"
    )


def proposal_issues(store, areas, bounds=None) -> list[str]:
    """Disjoint counts over the union. Only the human sees why an item is absent."""
    if not areas:
        return []
    proposed = proposal_keys(areas)
    missing = Counter()
    shared = 0
    for key in proposed:
        if store.is_selected(key):
            shared += 1
            continue
        candidate = store.get(*key)
        sheet, row, col = key
        if bounds is not None and (sheet not in bounds or row > bounds[sheet][0] or col > bounds[sheet][1]):
            reason = "未取得"
        elif candidate is None:
            reason = "空欄" if store.is_loaded(*key) else "未取得"
        elif candidate.selectable and candidate.value_type != "blank":
            reason = "未選択"
        else:
            reason = {"blank": "空欄", "uncalculated": "未計算", "error": "エラー"}.get(candidate.value_type, "非対応")
        missing[reason] += 1
    issues = []
    outside = store.count - shared
    if outside:
        issues.append(f"AIの提案範囲外のセルが {outside} 件含まれています．")
    if missing:
        counts = "，".join(
            f"{kind} {missing[kind]} 件"
            for kind in ("未取得", "空欄", "未計算", "エラー", "非対応", "未選択")
            if missing[kind]
        )
        issues.append(f"提案内 {shared}/{len(proposed)} 件．対象に含まれない位置：{counts}．")
    return issues


@dataclass(frozen=True)
class MaskReport:
    """Distinct counts for mask targets so excluded and unchanged cells are not implied as changed."""

    added_changed: int = 0
    unadded_changed: int = 0
    unchanged: int = 0
    blank_excluded: int = 0
    boolean_excluded: int = 0
    other_excluded: int = 0
    added_total: int = 0
    unadded_total: int = 0


def mask_change_report(
    store, areas, targets, changed, *, selected_only=False, fully_loaded=False, clear=False
) -> MaskReport:
    """Count actual changes split by selected/unselected cells and by excluded value kinds."""
    areas = tuple(areas or ())
    changed_keys = set(changed)
    selected = set(store.selected_keys_in_areas(areas)) if areas else set()
    added_changed = sum(1 for key in changed_keys if key in selected) if areas else len(changed_keys)
    unadded_changed = len(changed_keys) - added_changed
    if selected_only:
        candidates = [(key, store.get(*key)) for key in selected]
        blank = sum(1 for _, candidate in candidates if candidate is not None and candidate.value_type == "blank")
        boolean = sum(1 for _, candidate in candidates if candidate is not None and candidate.value_type == "boolean")
        other = sum(
            1
            for _, candidate in candidates
            if candidate is None or candidate.value_type not in ("number", "string", "blank", "boolean")
        )
        maskable = sum(
            1 for _, candidate in candidates if candidate is not None and candidate.value_type in ("number", "string")
        )
        unchanged = max(0, maskable - sum(1 for key in changed_keys if key in selected))
        added_total = len(selected)
        unadded_total = max(0, ranges_union_size(areas) - added_total) if areas else 0
        return MaskReport(added_changed, unadded_changed, unchanged, blank, boolean, other, added_total, unadded_total)
    known_keys = set(store.known_keys_in_areas(areas)) if areas else set(store._cells)
    values = {key: store.get(*key) for key in known_keys}
    maskable_keys = {
        key
        for key, candidate in values.items()
        if candidate is not None and candidate.value_type in ("number", "string")
    }
    boolean = sum(1 for candidate in values.values() if candidate is not None and candidate.value_type == "boolean")
    blank_known = sum(1 for candidate in values.values() if candidate is not None and candidate.value_type == "blank")
    other = sum(
        1
        for candidate in values.values()
        if candidate is None or candidate.value_type not in ("number", "string", "blank", "boolean")
    )
    blank = blank_known + (max(0, ranges_union_size(areas) - len(known_keys)) if fully_loaded and areas else 0)
    target_keys = set(targets)
    unchanged = len(maskable_keys - target_keys) if clear else len(target_keys - changed_keys)
    added_total = len(selected)
    unadded_total = max(0, ranges_union_size(areas) - len(selected)) if areas else 0
    return MaskReport(
        added_changed, unadded_changed, max(0, unchanged), blank, boolean, other, added_total, unadded_total
    )


def search_results_usable(hits, originals, store, *, results_generation, search_generation) -> bool:
    """True only when results belong to the current search conditions and cell values are unchanged."""
    if not hits or results_generation != search_generation:
        return False
    return all(key in originals and store.get(*key) == originals[key] for key in hits)


def still_matching_search_keys(keys, matches, query, mode, store):
    """Re-check search-proposal matches against the newest values already loaded.

    A match whose search cell was reloaded into ``store`` must still satisfy
    ``query``/``mode``. Unchanged cells keep the original result without
    re-running a regex, and cells with no loaded value yet (a search fetch
    never enters the store) keep theirs because no newer value is on hand;
    that fetches nothing. A cell whose tile is loaded but now blank no
    longer matches. Returns the kept keys and how many were excluded.
    """
    requested = list(keys)
    kept: list = []
    changed: list[Candidate] = []
    for key in requested:
        current = store.get(*key)
        if current is None:
            if not store.is_loaded(*key):
                kept.append(key)
            continue
        if current == matches.get(key):
            kept.append(key)
        else:
            changed.append(current)
    if changed:
        try:
            found = match_candidates(changed, query, mode)
        except Exception:
            found = {}
        kept.extend(
            (candidate.sheet, *split_cell(candidate.cell))
            for candidate in changed
            if (candidate.sheet, *split_cell(candidate.cell)) in found
        )
    return kept, len(requested) - len(kept)


def regex_mask_revalidation(keys, captured, matched_indices, store):
    """Split captured regex matches by whether the cell still holds the captured value.

    Indices came from values snapshot before the worker ran; a tile reload in
    between can replace a cell. Unchanged matched cells keep their result.
    Every changed cell (matched or not) is stale: its apply-time value was
    never evaluated, so it must not be masked from the stale result, and the
    caller takes it out of the selection instead of sharing it unmasked
    under the stale intent. Returns (keys to mask, stale keys).
    """
    matched = {keys[index] for index in matched_indices if 0 <= index < len(keys)}
    apply_keys = []
    stale_keys = []
    for key, candidate in zip(keys, captured):
        if store.get(*key) != candidate:
            stale_keys.append(key)
        elif key in matched:
            apply_keys.append(key)
    return apply_keys, stale_keys


def selection_snapshot(store):
    """Freeze the confirmed selection: keys with mask groups, and each target cell's candidate."""
    keys = store.selected_keys()
    return keys, {key: store.get(*key) for key, _group in keys}


def selection_snapshot_changed(store, snapshot) -> bool:
    """True when the selection, mask groups or target values differ from ``snapshot``.

    Reloading unrelated tiles (or the same values) leaves this False; a
    reload that drops or changes a shared cell makes it True even if the
    caller still holds the payload built before confirmation.
    """
    keys, values = snapshot
    if store.selected_keys() != keys:
        return True
    return any(store.get(*key) != candidate for key, candidate in values.items())


def denial_candidates(store, areas, bounds: dict[str, tuple[int, int]]) -> list[tuple[str, int, int]]:
    """Return unselected proposed keys that exist within known sheet grid bounds."""
    return sorted(
        key
        for key in proposal_keys(areas)
        if not store.is_selected(key)
        and key[0] in bounds
        and 1 <= key[1] <= bounds[key[0]][0]
        and 1 <= key[2] <= bounds[key[0]][1]
    )


def resolve_suggestion(suggestion: Suggestion, sheets: list[SheetInfo]) -> Suggestion:
    """Resolve sheet_id-based ranges/notes/groups against loaded sheets for human review."""
    if not suggestion.ranges and not suggestion.search_suggestions:
        return suggestion
    resolved_ranges = []
    mapping = {}
    for area in suggestion.ranges:
        resolved = resolve_range(area, sheets) if area.sheet_id is not None else area
        target = resolved if resolved is not None else area
        resolved_ranges.append(target)
        mapping[area] = target
    resolved_notes = tuple(
        (mapping.get(area, resolve_range(area, sheets) or area), note) for area, note in suggestion.notes
    )
    resolved_groups = tuple(
        (resolve_range(area, sheets) or area if area.sheet_id is not None else area, name)
        for area, name in suggestion.groups
    )
    resolved_rules = tuple(
        (resolve_range(area, sheets) or area, group, mode, query) for area, group, mode, query in suggestion.mask_rules
    )
    # Search areas stay a separate field: they never join ranges, denials or reports.
    resolved_searches = tuple(
        replace(item, area=resolve_range(item.area, sheets) or item.area) for item in suggestion.search_suggestions
    )
    return replace(
        suggestion,
        ranges=tuple(resolved_ranges),
        notes=resolved_notes,
        groups=resolved_groups,
        mask_rules=resolved_rules,
        search_suggestions=resolved_searches,
    )


@dataclass(frozen=True)
class MaskScopeCounts:
    """Counts visible without loading unread cells, for mask tooltips and checks."""

    scope: str
    added_total: int = 0
    added_maskable: int = 0
    added_masked: int = 0
    known_maskable: int = 0
    known_masked: int = 0
    has_unread: bool | None = None


def _mask_counts(store, keys) -> tuple[int, int]:
    """(cells that can be masked, cells already masked) among *keys*."""
    maskable = [
        key
        for key in keys
        if (candidate := store.get(*key)) is not None and candidate.value_type in ("string", "number")
    ]
    return len(maskable), sum(map(store.is_masked, maskable))


def mask_scope_counts(store, areas, *, scope: str, sheet_bounds=None) -> MaskScopeCounts:
    """Count current mask targets without touching or fetching unread cells."""
    areas = tuple(areas or ())
    effective = "added" if scope == "added" else "whole"
    if not areas:
        return MaskScopeCounts(effective)
    if effective == "added":
        selected = store.selected_keys_in_areas(areas)
        maskable, masked = _mask_counts(store, selected)
        return MaskScopeCounts(effective, added_total=len(selected), added_maskable=maskable, added_masked=masked)
    known_maskable, known_masked = _mask_counts(store, store.known_keys_in_areas(areas))
    has_unread: bool | None = None
    if sheet_bounds:
        has_unread = False
        for area in areas:
            bounds = sheet_bounds.get(area.sheet)
            if bounds is None:
                continue
            rows, cols = bounds
            if area.size > 100_000:
                has_unread = None
                break
            if store.missing_tile_count(area, rows, cols) > 0:
                has_unread = True
                break
    return MaskScopeCounts(effective, known_maskable=known_maskable, known_masked=known_masked, has_unread=has_unread)


def mask_scope_tooltip(counts: MaskScopeCounts, *, has_areas: bool, clear: bool = False) -> str:
    """Short tooltip describing what clicking 仮名化 / 仮名解除 will affect."""
    if not has_areas:
        if counts.scope == "added":
            return "選択範囲を指定すると対象件数を表示します．追加済みだけが対象で，未追加・未読は変更しません．"
        return "選択範囲を指定すると対象件数を表示します．未追加セルも含みます．"
    if counts.scope == "added":
        if not counts.added_total:
            return "範囲内に追加済みのセルはありません（0 件）．全体には切り替えません．"
        if clear:
            return (
                f"解除対象：追加済みで仮名化中 {counts.added_masked} 件"
                f"（範囲内の追加済み {counts.added_total} 件）．未追加・未読は変更しません．"
            )
        return (
            f"対象：追加済みの文字列・数値 {counts.added_maskable} 件"
            f"（範囲内の追加済み {counts.added_total} 件，うち仮名化中 {counts.added_masked} 件）．"
            "未追加・未読は変更しません．"
        )
    if clear:
        return f"解除対象：仮名化中 {counts.known_masked} 件（未追加含む）．未読範囲は読み込みません．"
    if counts.has_unread is False:
        return (
            f"対象：{counts.known_maskable} 件（未追加含む，うち仮名化中 {counts.known_masked} 件）．"
            "後から追加するセルにも適用します．"
        )
    return (
        f"対象：読込済み {counts.known_maskable} 件（未追加含む，うち仮名化中 {counts.known_masked} 件）"
        "と未読範囲．先に読み込み，後から追加するセルにも適用します．"
    )


def mask_result_text(report: MaskReport, clear: bool, scope: str) -> str:
    excluded = []
    if report.blank_excluded:
        excluded.append(f"空欄{report.blank_excluded}件")
    if report.boolean_excluded:
        excluded.append(f"真偽値{report.boolean_excluded}件")
    if report.other_excluded:
        excluded.append(f"その他{report.other_excluded}件")
    excluded_text = "・".join(excluded)
    if not (report.added_changed or report.unadded_changed):
        details = []
        if scope == "added":
            details.append(f"範囲内の追加済み {report.added_total} 件")
            if report.unadded_total:
                details.append(f"未追加 {report.unadded_total} 件は変更なし")
        if report.unchanged:
            details.append(f"変更不要 {report.unchanged} 件")
        if excluded_text:
            details.append(f"対象外 {excluded_text}")
        return "変更はありません．" + ("，".join(details) + "．" if details else "仮名化できるのは文字列と数値です．")
    if clear:
        if scope == "added":
            parts = [f"追加済み{report.added_changed}件の仮名化を解除"]
            if report.unadded_total:
                parts.append(f"未追加{report.unadded_total}件は変更なし")
            if report.unchanged:
                parts.append(f"仮名なし{report.unchanged}件")
            if excluded_text:
                parts.append(f"対象外 {excluded_text}")
            return "．".join(parts) + "（Ctrl+Z で戻せます）"
        return (
            f"追加済み{report.added_changed}件と未追加{report.unadded_changed}件の仮名化を解除しました"
            "（Ctrl+Z で戻せます）"
        )
    if scope == "added":
        parts = [f"追加済み{report.added_changed}件を仮名化"]
        if report.unadded_total:
            parts.append(f"未追加{report.unadded_total}件は変更なし")
        if report.unchanged:
            parts.append(f"変更不要{report.unchanged}件")
        if excluded_text:
            parts.append(f"対象外 {excluded_text}")
        return "．".join(parts) + "（Ctrl+Z で戻せます）"
    parts = [f"追加済み{report.added_changed}件と未追加{report.unadded_changed}件に設定", "後から追加するセルにも適用"]
    if report.unchanged:
        parts.append(f"変更不要{report.unchanged}件")
    if excluded_text:
        parts.append(f"対象外 {excluded_text}")
    return "．".join(parts) + "（Ctrl+Z で戻せます）"


def existing_mask_conflicts(store, areas, mask_proposal: Suggestion) -> set[tuple[str, int, int]]:
    """Selectable keys in ``areas`` already masked under a different group than the proposal."""
    target_keys = {key for area in areas for key in store.selectable_keys_in(area)}
    conflicts: set[tuple[str, int, int]] = set()
    for key, name in store.mask_targets(mask_proposal.groups).items():
        if key in target_keys and store.is_masked(key) and store.group_for(key) != name:
            conflicts.add(key)
    for rule_area, group, mode, query in mask_proposal.mask_rules:
        for key in target_keys:
            if not rule_area.contains(key) or not store.is_masked(key) or store.group_for(key) == group:
                continue
            candidate = store.get(*key)
            if not candidate or candidate.value_type not in ("string", "number"):
                continue
            # A regex match is known only after the timed bulk check at apply
            # time, so every existing different-group mask here is a conflict.
            if mode == "正規表現":
                conflicts.add(key)
            elif value_matches(candidate.value, query, mode):
                conflicts.add(key)
    return conflicts


def search_status_text(view, run) -> str:
    """Status line for one search proposal from its view and run (``run`` may be None)."""
    if view.error:
        return view.error
    if run is None:
        return "未開始"
    done, total, found = run.progress
    if run.is_running:
        return f"検索中… {done}/{total}，一致 {found} 件"
    if run.is_complete:
        return "完了（全範囲を検索済み）・一致 0 件" if not found else f"完了・一致 {found} 件"
    if run.error == "中止":
        return f"中止（{done}/{total} まで）・一致 {found} 件は暫定"
    return f"途中で失敗（{done}/{total} まで）・一致 {found} 件は暫定"


def edited_search_view(base, area_text, mode, query, columns_text, sheets):
    """Re-validate the panel's edited fields; edits never touch the selection."""
    try:
        area = parse_range(area_text.strip(), max_cells=None)
    except ValueError:
        return replace(base, error="検索範囲はシート指定の1列のA1範囲で入力してください．")
    text = columns_text.replace("，", ",").replace("、", ",").replace(" ", "").upper()
    if text:
        try:
            columns = parse_result_columns(text)
        except ValueError:
            return replace(base, error="追加する列は，A,F のような列文字で入力してください．")
    else:
        columns = ()
    edited = SearchSuggestion(area, mode, query, columns)
    return normalize_search_suggestions([edited], sheets)[0]


def cell_review_unsaved_items(
    *,
    selection_changed: bool = False,
    unadded_masks: bool = False,
    ignore_proposed_masks: bool = False,
    denials_changed: bool = False,
    search_edited: bool = False,
    feedback_texts=(),
    feedback_sent: bool = False,
) -> tuple[str, ...]:
    """Items that closing the cell review screen without sharing/saving would lose."""
    from spsheet_core import task_shell

    extras = []
    if unadded_masks:
        extras.append("未追加セルの仮名化")
    if ignore_proposed_masks:
        extras.append("AIの仮名化提案の無視設定")
    if denials_changed:
        extras.append("却下候補の選択")
    if search_edited:
        extras.append("検索提案の入力")
    return task_shell.unsaved_items(
        selection_changed=selection_changed,
        feedback_texts=feedback_texts,
        feedback_sent=feedback_sent,
        extras=extras,
    )


def search_editors_changed(views, editor_values, format_columns) -> bool:
    """True when any search-proposal field differs from its normalized starting value."""
    for index, view in enumerate(views or ()):
        values = editor_values.get(index)
        if not values:
            continue
        initial = {
            "area": view.area.a1,
            "query": view.query,
            "mode": view.mode,
            "columns": format_columns(view.result_columns),
        }
        if any(values.get(key) != expected for key, expected in initial.items()):
            return True
    return False


def outcome_report(suggestion: Suggestion, saves: list, unsaved: int) -> str:
    """What became of the AI's suggestion, for the AI: counts only, no cell values or paths.

    Each save is (spreadsheet ID, {(tab title, row, column)}, {tab title: tab ID}) as the screen had them then.
    """
    mine = [save for save in saves if suggestion.spreadsheet_id in (None, save[0])]
    # One identity per saved cell, by tab ID: a tab renamed between two saves stays one tab.
    saved = [
        (title, (sid, tab_ids.get(title, title), row, col)) for sid, keys, tab_ids in mine for title, row, col in keys
    ]
    union = {key for _title, key in saved}
    lines = ["review-cells の結果（セルの値とファイルの場所は含まない）:"]
    lines.append(
        f"- 保存: {len(mine)} 回，計 {len(union)} セル"
        if mine
        else "- 保存: なし（保存せずに閉じた，または別のスプレッドシートだけを保存した）"
    )
    inside: set = set()
    for requested in suggestion.ranges:
        # A proposal names its tab by ID or by the title it had when saved.
        matched = {
            key
            for title, key in saved
            if (key[1] == requested.sheet_id if requested.sheet_id is not None else title == requested.sheet)
            and requested.contains((requested.sheet, *key[2:]))
        }
        inside |= matched
        count = len({key[2:] for key in matched})
        lines.append(f"- 提案 {requested.a1}: " + (f"{count}/{requested.size} セルを保存" if count else "保存なし"))
    if suggestion.ranges and union - inside:
        lines.append(f"- 提案範囲の外で保存: {len(union - inside)} セル")
    if unsaved:
        lines.append(f"- 保存されないまま閉じた選択: {unsaved} 件")
    if mine:
        lines.append("- 手動保存したファイルは自分で確認する．AIからの依頼では共有を別途確定する")
    return "\n".join(lines)
