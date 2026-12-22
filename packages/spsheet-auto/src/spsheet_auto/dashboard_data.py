"""Tk-independent data, formatting and judgments for the management dashboard."""

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from spsheet_core import ID, access, management_reads, outcome, projects, quote_sheet

from . import diagnostics

RECOVERY = {
    "DISPATCHING": "処理が続いている可能性があります．再送せず，実行側で処理が終わったかを確認し，対象の状態を調べてください．",
    "UNKNOWN": "再送せず，依頼番号で特定し，対象の変更履歴を確認してください．",
    "HISTORY_PENDING": "履歴が確定していません．再実行せず，処理結果と保存先，履歴DBの状態を確認してください．",
    "VISIBLE_UNCONFIRMED": "すでに共有された可能性があります．再共有せず，共有先のファイルと共有記録を照合してください．",
}
# Display names for recorded codes. The code itself stays visible where people reconcile records.
ATTEMPT_STATES = {
    "DISPATCHING": "送信中・要照合",
    "UNKNOWN": "結果不明",
    "VISIBLE_UNCONFIRMED": "共有の結果不明",
    "APPLIED": "適用済み",
    "REJECTED_NOT_APPLIED": "送信拒否",
    "ABORTED_PRE_SEND": "適用前に停止",
    "NOOP": "変更なし",
    "DECLINED": "見送り",
    "EXPORTED": "候補出力済み",
    "PRIVATE_STAGE": "非公開で準備中",
    "READY": "共有準備済み",
    "PUBLISHED": "共有済み",
    "PREPARED": "準備中",
    "REVIEW": "確認中",
}
# Unsent outcomes that `spsheet-write retry` may reopen; the engine decides again under the execution lock.
RETRYABLE_STATES = frozenset({"DECLINED", "ABORTED_PRE_SEND", "REJECTED_NOT_APPLIED", "PREPARED", "REVIEW", "READY"})


def retry_offered(action, state, *, undo=False):
    # An undo attempt is never offered the normal proposal-file review:
    # its restore plan is built in memory, not picked from a proposal file.
    return not undo and action in ("sheets_write", "gas") and state in RETRYABLE_STATES


ATTEMPT_ACTIONS = {
    "sheets_write": "Sheets変更",
    "pivot_create": "ピボット作成",
    "read": "データ取得",
    "gas": "GAS候補",
    "release": "共有",
}
EFFECTS = {
    "none": "反映なし",
    "applied": "適用済み",
    "unknown": "不明",
    "exported": "候補出力済み",
    "published": "共有済み",
    "possibly_visible": "共有された可能性あり",
}
RESOLUTIONS = {
    "unresolved": "未照合",
    "verified_applied": "適用を確認済み",
    "verified_not_applied": "未適用を確認済み",
    "manual_review": "人が照合中",
}
PHASES = {
    "INTENT": "出力前の記録",
    "EXPORTED": "出力済み",
    "ABORTED": "中止",
    "PENDING": "確定待ち",
    "CONFIRMED": "確定",
}
HISTORY_PAGE_SIZE = 100
HISTORY_SEARCH_DELAY_MS = 180
HISTORY_FILTERS = {
    "すべて": None,
    "取得・適用": "applied",
    "見送り・禁止・停止": "failure",
    "結果不明": "unresolved",
}


def is_spreadsheet(book):
    """Whether a history book key is a spreadsheet ID that Sheets can open or be asked about.

    Standalone scripts are recorded under a label (独立型スクリプト[-名前]) or ``gas-standalone:…`` instead.
    """
    return bool(book and ID.fullmatch(book))


def labelled(names, code):
    return f"{names[code]}（{code}）" if code in names else code


def attempt_state(state, effect, action=None, reason=None):
    if state == "DECLINED" and reason == "vetoed":
        return "却下"
    if state == "HISTORY_PENDING":
        if effect == "exported":
            return "候補出力済み・履歴未確定"
        return "未適用・履歴未確定" if effect == "none" else "処理済み・履歴未確定"
    if action == "gas":
        if state in ("ABORTED_PRE_SEND", "REJECTED_NOT_APPLIED"):
            return "候補出力前に停止"
        if state == "READY":
            return "候補出力の準備済み"
        if state == "DISPATCHING":
            return "候補出力中・要照合"
    if action == "read" and state == "NOOP":
        return "照合済み"
    return ATTEMPT_STATES.get(state, "状態確認が必要")


def attempt_counts(action, selected, unselected):
    if not selected and not unselected:
        return ""
    # Sheets writes record plan operations; GAS candidates record edits.
    # Other kinds record no selection counts, so stay neutral if a row has any.
    unit = (
        "GASの変更数"
        if action == "gas"
        else (
            "変更番号の数（確認画面では，一緒に適用する番号を1行にまとめます）"
            if action in ("sheets_write", "write", "pivot_create")
            else "件数"
        )
    )
    if not selected:
        # The pre-approval reservation stores (0, N), not a decision to exclude N.
        text = f"提案 {unselected}件・承認記録なし"
    else:
        text = f"提案　{selected + unselected}件\n選択　{selected}件\n未選択　{unselected}件"
    return f"{unit}\n{text}\n"


def history_labels(store, row, *, vetoed=None):
    attempt_id, _, _, _, _, action, state, _selected, _unselected, effect, _ = row
    if state == "DECLINED":
        if vetoed is None:
            reason = store.attempt_reason(attempt_id)
        else:
            reason = "vetoed" if attempt_id in vetoed else None
    else:
        reason = None
    operation = ATTEMPT_ACTIONS.get(action, "内容")
    return attempt_state(state, effect, action, reason), operation


def history_exact_ref(query):
    """Return the stored form only for a complete generated reference number."""
    folded = query.casefold()
    if re.fullmatch(r"r-[0-9a-f]{32}", folded):
        return "R-" + folded[2:]
    if re.fullmatch(r"att-[0-9a-f]{32}", folded) or re.fullmatch(r"[0-9a-f]{64}", folded):
        return folded
    return None


def load_history_context(store, *, titles=None):
    if titles is None:
        titles = store.book_titles()
    return titles, management_reads.vetoed_attempt_ids(store)


def partial_history_search(query):
    """True when a search uses the partial SQL path instead of the exact/empty one."""
    stripped = query.strip()
    return bool(stripped) and history_exact_ref(stripped) is None


# SQLite LIKE folds only ASCII letters, so display-label matching below folds
# only A-Z as well. Full Unicode casefold expansions (for example ß -> ss)
# intentionally do not match.
_ASCII_FOLD = str.maketrans({chr(c): chr(c + 32) for c in range(ord("A"), ord("Z") + 1)})


def _history_search_clause(query):
    """Build the parameterized SQL OR group for a partial history search.

    Covers the identifier/book/title columns with LIKE, and the displayed
    status/action names by reversing each display label to the state/action
    codes that produce it (including the vetoed, history-pending, GAS and
    read overrides in ``attempt_state``). The caller owns the display names,
    so the labels are taken from ``attempt_state``/the name tables here and
    only the codes and pattern reach SQL as parameters.
    """
    folded = query.translate(_ASCII_FOLD)
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    text_columns = (
        "attempts.attempt_id",
        "attempts.request_ref",
        "attempts.proposal_ref",
        "attempts.book",
        "books.title",
    )
    clauses = ["(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in text_columns) + ")"]
    params = [pattern] * len(text_columns)

    def add_status(label, clause, clause_params=()):
        if folded in label.translate(_ASCII_FOLD):
            clauses.append(clause)
            params.extend(clause_params)

    vetoed = "EXISTS (SELECT 1 FROM attempt_reasons r WHERE r.attempt_id=attempts.attempt_id AND r.reason='vetoed')"
    add_status(attempt_state("DECLINED", "", None, "vetoed"), f"attempts.state='DECLINED' AND {vetoed}")
    add_status(attempt_state("DECLINED", "", None), f"attempts.state='DECLINED' AND NOT {vetoed}")
    add_status(
        attempt_state("HISTORY_PENDING", "exported", None),
        "attempts.state='HISTORY_PENDING' AND attempts.effect='exported'",
    )
    add_status(
        attempt_state("HISTORY_PENDING", "none", None), "attempts.state='HISTORY_PENDING' AND attempts.effect='none'"
    )
    add_status(
        attempt_state("HISTORY_PENDING", "", None),
        "attempts.state='HISTORY_PENDING' AND attempts.effect NOT IN ('exported','none')",
    )
    add_status(
        attempt_state("ABORTED_PRE_SEND", "", "gas"),
        "attempts.action='gas' AND attempts.state IN ('ABORTED_PRE_SEND','REJECTED_NOT_APPLIED')",
    )
    add_status(attempt_state("READY", "", "gas"), "attempts.action='gas' AND attempts.state='READY'")
    add_status(attempt_state("DISPATCHING", "", "gas"), "attempts.action='gas' AND attempts.state='DISPATCHING'")
    add_status(attempt_state("NOOP", "", "read"), "attempts.action='read' AND attempts.state='NOOP'")
    gas_overridden = {"ABORTED_PRE_SEND", "REJECTED_NOT_APPLIED", "READY", "DISPATCHING"}
    for code, label in ATTEMPT_STATES.items():
        if code == "DECLINED" or folded not in label.translate(_ASCII_FOLD):
            continue  # DECLINED is split by the vetoed reason above.
        if code in gas_overridden:
            add_status(label, "attempts.state=? AND attempts.action<>'gas'", (code,))
        elif code == "NOOP":
            add_status(label, "attempts.state=? AND attempts.action<>'read'", (code,))
        else:
            add_status(label, "attempts.state=?", (code,))
    known_states = tuple(sorted(access.ATTEMPT_STATES))
    add_status(
        attempt_state("\x00unknown", "", None),
        "attempts.state NOT IN (" + ",".join("?" for _ in known_states) + ")",
        known_states,
    )
    for code, label in ATTEMPT_ACTIONS.items():
        if folded in label.translate(_ASCII_FOLD):
            clauses.append("attempts.action=?")
            params.append(code)
    if folded in ATTEMPT_ACTIONS.get("\x00unknown", "内容").translate(_ASCII_FOLD):
        clauses.append("attempts.action NOT IN (" + ",".join("?" for _ in ATTEMPT_ACTIONS) + ")")
        params.extend(ATTEMPT_ACTIONS)
    return " OR ".join(clauses), tuple(params)


def search_history(store, query, *, status_class=None, cursor=None, limit=100):
    query = query.strip()
    ref = history_exact_ref(query)
    if ref is not None or not query:
        return store.attempt_history_page(status_class=status_class, ref=ref, cursor=cursor, limit=limit)

    # Partial matching runs in SQL (title JOIN, label reverse lookup, LIMIT),
    # so only the requested page is read.
    return store.attempt_history_page(
        status_class=status_class, cursor=cursor, limit=limit, search_clause=_history_search_clause(query)
    )


def history_page(store, query, *, status_class=None, cursor=None):
    fetched = search_history(store, query, status_class=status_class, cursor=cursor, limit=HISTORY_PAGE_SIZE + 1)
    return fetched[:HISTORY_PAGE_SIZE], len(fetched) > HISTORY_PAGE_SIZE


def attempt_notes(store, attempt_id, *, include_codes=True):
    """What a read attempt fetched and why an attempt stopped, as detail lines."""
    lines = ""
    row = store.db.execute(
        "SELECT basis FROM publication_intents WHERE attempt_id=? AND scope='structure'", (attempt_id,)
    ).fetchone()
    if row:
        try:
            basis = json.loads(row[0])
        except ValueError, TypeError:
            basis = None
        if (
            isinstance(basis, dict)
            and basis.get("disclosure") in ("full", "limited")
            and type(basis.get("confirmed")) is bool
        ):
            level = "シート名や文字も共有" if basis["disclosure"] == "full" else "シート名や文字を伏せる"
            decision = "人が確認" if basis["confirmed"] else "確認なしで取得"
            if basis.get("detail_requested") is True:
                decision += "・シート名や文字も共有するよう依頼あり"
            lines += f"\n今回共有する内容の判断　{level}（{decision}）"
        else:
            lines += "\n今回共有する内容の判断　記録なし／判定不能"
    job = store.db.execute("SELECT operations FROM jobs WHERE digest=?", (attempt_id,)).fetchone()
    if job and job[0]:
        lines += f"\n内容　{job[0]}"
    selection = store.db.execute(
        "SELECT o.selected_op_ids, a.selected_count, a.state FROM attempts a "
        "JOIN reservation_owners o ON o.owner_attempt=a.attempt_id "
        "WHERE a.attempt_id=? AND a.action='sheets_write' AND a.selected_count>0",
        (attempt_id,),
    )
    for encoded, count, _state in selection:
        ids = json.loads(encoded)
        if len(ids) == count:
            lines += f"\n送信した変更番号　{'・'.join(str(int(i) + 1) for i in ids)}"
            break
    reason = store.attempt_reason(attempt_id)
    if reason:
        stage = store.attempt_stage(attempt_id)
        if stage in outcome.STAGES:
            text = labelled(outcome.STAGES, stage) if include_codes else outcome.STAGES[stage]
            lines += f"\n段階　{text}"
        if reason in outcome.REASONS:
            text = labelled(outcome.REASONS, reason) if include_codes else outcome.REASONS[reason]
            lines += f"\n理由　{text}"
    return lines


def attempt_evidence(store, attempt_id, state):
    candidate = store.gas_candidate_intent(attempt_id)
    if candidate:
        ident, digest, base, phase = candidate
        return (
            f"\n\nGAS候補の記録　{labelled(PHASES, phase)}\n候補ID　{ident}\n元にした版　{base}\nSHA-256　{digest}"
            + ("\n出力の有無と内容を照合し，再出力しないでください．" if phase == "INTENT" else "")
        )
    receipt = store.publication_receipt(attempt_id)
    if not receipt:
        return ""
    project, scope, locator, digest, phase = receipt
    if state == "PUBLISHED" and phase == "CONFIRMED":
        return (
            f"\n\n共有の記録　{labelled(PHASES, phase)}\n案件　{project}\n範囲　{scope}\n"
            f"保存先　{locator}\nSHA-256　{digest}"
        )
    if phase == "PENDING":
        return f"\n\n共有の結果不明\n案件　{project}\n範囲　{scope}\n照合先　{locator}\nSHA-256　{digest}"
    return ""


def file_proposal_ref(store, attempt_id, proposal_ref):
    """Original proposal fingerprint identifying the attempt's proposal file.

    A veto-filtered trial records the subset fingerprint as its proposal
    reference, while its reservation keeps the original proposal fingerprint
    that identifies the file on disk. Resolve through that reservation (by
    claimed digest first, then by owning attempt for recovery reservations,
    whose reservation digest is the retry attempt ID); otherwise return the
    recorded reference unchanged. Callers resolve this on the UI thread and
    pass the plain value to ``find_proposal`` workers.
    """
    if not proposal_ref:
        return proposal_ref
    row = store.db.execute("SELECT proposal_ref FROM reservation_owners WHERE digest=?", (proposal_ref,)).fetchone()
    if row:
        return row[0]
    refs = {
        found[0]
        for found in store.db.execute(
            "SELECT proposal_ref FROM reservation_owners WHERE owner_attempt=?", (attempt_id,)
        )
    }
    return refs.pop() if len(refs) == 1 else proposal_ref


def find_proposal(proposal_ref, location, root=Path("projects"), *, original_ref=None):
    """The proposal file recorded with the attempt, only while its fingerprint still matches.

    ``location`` is the (project, file name) from ``Store.attempt_proposal``.
    ``original_ref`` is the original proposal fingerprint linked to a subset
    trial through its reservation (see ``file_proposal_ref``); the file
    matches when its fingerprint equals either reference, so an edited file
    still returns None either way. Nothing is scanned: an attempt without a
    location, or a file that moved or changed, returns None and the person
    picks the file.
    """
    if not proposal_ref or not location:
        return None
    from spsheet_write.changes import load_plan
    from spsheet_write.engine import fingerprint

    try:
        project, file = access.proposal_location(*location)
        path = projects.direct(projects.direct(root / project / "changes") / file)
        found = fingerprint(load_plan(path))
        return path if found == proposal_ref or (original_ref and found == original_ref) else None
    except Exception:  # Moved, edited or unreadable: the person chooses the file instead.
        return None


def record_resolution(store, attempt_id, current, *, applied):
    """Record what the person verified for an unknown result. Never sends anything.

    Applied keeps duplicate prevention; not applied makes the proposal re-reviewable by a person.
    """
    with access.exclusive(access.home()):
        return store.resolve_write(attempt_id, current, applied=applied)


def history_pending_result(store, attempt_id):
    """The recorded effect of a Sheets HISTORY_PENDING attempt, or None.

    ``mark_unrecorded`` already stored the known ACK or refusal effect
    ("applied" / "none") when only the history write failed. Only a
    ``sheets_write`` attempt in HISTORY_PENDING with one of those
    recorded effects has a direction to settle; GAS candidates, reads
    and every other state return None here and stay unsettled by this
    path. Reading the recorded row never touches the sheet.
    """
    if not attempt_id:
        return None
    attempt = store.attempt(attempt_id)
    if not attempt or attempt[5] != "sheets_write" or attempt[6] != "HISTORY_PENDING":
        return None
    if attempt[9] == "applied":
        return True
    if attempt[9] == "none":
        return False
    return None


def history_pending_report(applied):
    """Dialog text showing the already-recorded result of a HISTORY_PENDING attempt.

    The pre-send values were dropped when the known effect was recorded,
    so there is nothing to compare against the sheet. The person
    confirms the recorded result through the existing manual dialog;
    nothing is recorded automatically and nothing is resent.
    """
    if applied:
        return (
            "この変更は，反映されたことを確認済みです．履歴だけが確定していません．\n"
            "次の画面で「はい」を選ぶと確定します．"
        )
    return (
        "この変更は送信を拒否され，反映されていません．履歴だけが確定していません．\n"
        "次の画面で「いいえ」を選ぶと確定します．"
    )


def _count_index_entries(index):
    """Return (slot_count, entry_count) for a pseudonym index mapping without touching keys."""
    if not isinstance(index, dict):
        return 0, 0
    return len(index), sum(len(entries) for entries in index.values() if isinstance(entries, dict))


def project_pseudonym_status(project_name):
    """Read-only pseudonym status for one project. Never creates files or returns key bytes."""
    if not project_name:
        return {"state": "none", "slots": 0, "entries": 0, "message": "案件を選んでください．"}
    try:
        root = projects.project(project_name)
        try:
            identity = projects.read_project_id(root)
        except FileNotFoundError:
            return {
                "state": "missing",
                "slots": 0,
                "entries": 0,
                "message": "状態：仮名生成情報はまだありません（取り込みできます）．",
            }
    except OSError, ValueError:
        return {
            "state": "unknown",
            "slots": 0,
            "entries": 0,
            "message": "状態：仮名生成情報の状態を確認できません．",
        }

    try:
        registry = projects.direct(access.home() / "releases.sqlite")
        if not registry.exists():
            return {
                "state": "missing",
                "slots": 0,
                "entries": 0,
                "message": "状態：仮名生成情報はまだありません（取り込みできます）．",
            }
        if not registry.is_file() or registry.stat().st_nlink != 1:
            raise ValueError("registry")
        uri = registry.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_keys'").fetchone():
                return {
                    "state": "missing",
                    "slots": 0,
                    "entries": 0,
                    "message": "状態：仮名生成情報はまだありません（取り込みできます）．",
                }
            # Select 1 only — never load the secret key column into memory.
            if db.execute("SELECT 1 FROM project_keys WHERE project=?", (identity,)).fetchone() is None:
                return {
                    "state": "missing",
                    "slots": 0,
                    "entries": 0,
                    "message": "状態：仮名生成情報はまだありません（取り込みできます）．",
                }
            slots = entries = 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='name_index'").fetchone():
                for (encoded,) in db.execute("SELECT entries FROM name_index WHERE project=?", (identity,)):
                    mapping = json.loads(encoded)
                    if isinstance(mapping, dict):
                        slots += 1
                        entries += len(mapping)
            return {
                "state": "present",
                "slots": slots,
                "entries": entries,
                "message": (
                    f"状態：仮名生成情報があります（索引 {entries}件・{slots}分類）．別の情報では上書きできません．"
                ),
            }
    except OSError, ValueError, sqlite3.Error, json.JSONDecodeError:
        return {
            "state": "unknown",
            "slots": 0,
            "entries": 0,
            "message": "状態：仮名生成情報の状態を確認できません．",
        }


def save_project_pseudonyms(project_name, path):
    """Generate the bundle before publishing it as a new private file, returning safe counts."""
    from spsheet_get import cell_exports

    data = cell_exports.export_project_pseudonyms(projects.project(project_name))
    projects.write_new(Path(path), data, mode=0o600)
    slots, entries = _count_index_entries(json.loads(data).get("index"))
    return {"project": project_name, "slots": slots, "entries": entries, "bytes": len(data)}


def import_project_pseudonyms_summary(project_name, raw):
    """Import via cell_exports and return safe counts (never the key)."""
    from spsheet_get import cell_exports

    before = project_pseudonym_status(project_name)
    cell_exports.import_project_pseudonyms(projects.project(project_name), raw)
    file_slots, file_entries = _count_index_entries(json.loads(raw).get("index"))
    after = project_pseudonym_status(project_name)
    mode_label = "同じ鍵の情報を追加・照合" if before["state"] == "present" else "新規に取り込み"
    return {
        "project": project_name,
        "mode_label": mode_label,
        "file_slots": file_slots,
        "file_entries": file_entries,
        "total_slots": after["slots"],
        "total_entries": after["entries"],
        "bytes": len(raw),
    }


def history_title_updates(history_rows, row_actions, titles):
    """Only the displayed book-name column changes when metadata refreshes."""
    books = {row[0]: row[3] for row in history_rows}
    return [
        (iid, titles.get(books[attempt_id], "") or "—")
        for iid, (attempt_id, _refs) in row_actions.items()
        if attempt_id in books
    ]


def diagnostic_text(attempt, *, version, platform_name, stage=None, reason=None):
    """Return a deliberately small diagnostic without workbook or user data."""
    if not attempt:
        return f"spsheet-auto {version}\nOS {platform_name}"
    # stage and reason are fixed codes (outcome.STAGES / REASONS), never free text.
    summary = attempt_conclusion(attempt[6], attempt[9], attempt[10], attempt[5], reason)
    return (
        f"spsheet-auto {version}\nOS {platform_name}\n結論　{summary}\n\n開発者向けの記録\n"
        f"attempt={attempt[0]}\naction={attempt[5]}\nstate={attempt[6]}\n"
        f"stage={stage or '-'}\nreason={reason or '-'}\n"
        f"effect={attempt[9] or '結果不明'}\nresolution={attempt[10] or 'unresolved'}"
    )


def environment_check_summary(rows):
    """Format local environment diagnostics into a short badge, report text, and status."""
    items = list(rows)
    notice = diagnostics.BOUNDARY_NOTICE
    if not items:
        return (
            "環境: 確認項目なし",
            f"確認項目を取得できませんでした．\n\n{notice}",
            False,
        )
    passed = sum(1 for _, ok, _ in items if ok)
    total = len(items)
    failed = total - passed
    all_ok = failed == 0
    badge = f"環境: OK（{passed}/{total}）" if all_ok else f"環境: 要対応 {failed}件（{passed}/{total}）"
    header = f"結果　すべてOK（{passed}/{total}）" if all_ok else f"結果　要対応 {failed}件（{passed}/{total}）"
    lines = [header, ""]
    for label, ok, guidance in items:
        lines.append(f"{'OK' if ok else '要対応'}　{label}")
        if not ok and guidance:
            lines.append(f"  {guidance}")
    lines.extend(("", notice))
    return badge, "\n".join(lines), all_ok


def prepare_unresolved_write(store, attempt_id, plan):
    """Verify the attempt, proposal and selected operations before any network read."""
    from spsheet_write import engine
    from spsheet_write.changes import ChangePlan

    attempt = store.attempt(attempt_id)
    if (
        not attempt
        or attempt[5] != "sheets_write"
        or attempt[6] not in ("UNKNOWN", "DISPATCHING")
        or not isinstance(plan, ChangePlan)
        or plan.spreadsheet_id != attempt[3]
        or not attempt[2]
    ):
        raise ValueError("依頼と変更案が一致しないため，比較しません．")
    # A partial-send reservation keeps the original proposal digest and operation IDs.
    owners = store.db.execute(
        "SELECT DISTINCT selected_op_ids FROM reservation_owners WHERE owner_attempt=? AND proposal_ref=?",
        (attempt_id, engine.fingerprint(plan)),
    )
    original_ids = {operation_id: index for index, operation_id in enumerate(engine.selected_op_ids(plan))}
    selections = set()
    for (encoded,) in owners:
        try:
            ids = json.loads(encoded)
        except TypeError, ValueError:
            raise ValueError("送信対象を特定できないため，比較しません．") from None
        if not isinstance(ids, list) or any(type(i) is not str or i not in original_ids for i in ids):
            raise ValueError("送信対象を特定できないため，比較しません．")
        if ids and len(ids) == attempt[7] == len(set(ids)):
            selections.add(tuple(sorted(original_ids[i] for i in ids)))
    if len(selections) != 1:
        raise ValueError("送信対象を特定できないため，比較しません．")
    (selected,) = selections
    return selected


class UndoRecordMissing(ValueError):
    """Nothing to compare with is left, so only a person can say what an unknown undo did."""


def prepare_unresolved_undo(store, attempt_id):
    """``(plan, selected)`` for an unknown undo attempt, rebuilt in memory.

    An undo proposal exists only in memory, never as a file, so an unknown
    undo attempt cannot be compared through a proposal file. The prior
    trial is identified by the undo link and the proposal is rebuilt from
    the prior trial's saved undo record; the ordinary fingerprint, book
    and selection checks in ``prepare_unresolved_write`` still decide
    whether it may be compared. Every failure raises ``ValueError`` with a
    fixed message carrying no recorded values, and nothing is recorded.
    """
    from spsheet_write.undo import build_undo_plan

    try:
        prior_id = store.undo_prior_for(attempt_id)
        attempt = store.attempt(attempt_id) if attempt_id else None
        prior = store.attempt(prior_id) if prior_id else None
    except sqlite3.Error:
        raise ValueError("取り消しの記録を確認できないため，比較しません．") from None
    if (
        not prior_id
        or not attempt
        or not prior
        or attempt[5] != "sheets_write"
        or attempt[6] not in ("UNKNOWN", "DISPATCHING")
        or prior[3] != attempt[3]
    ):
        raise ValueError("依頼と変更案が一致しないため，比較しません．")
    try:
        payload = store.undo_snapshot(prior_id)
    except sqlite3.Error:
        raise ValueError("取り消しの記録を確認できないため，比較しません．") from None
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise UndoRecordMissing("取り消しに使う記録が残っていないため，比較しません．")
    cells = payload.get("cells")
    gids = set()
    if not isinstance(cells, list) or not cells:
        raise ValueError("取り消しの記録から変更案を作成できないため，比較しません．")
    for cell in cells:
        if not isinstance(cell, list) or not cell or type(cell[0]) is not int or cell[0] < 0:
            raise ValueError("取り消しの記録から変更案を作成できないため，比較しません．")
        gids.add(cell[0])
    # Tab names do not enter the fingerprint (only gids do), and the live
    # title is read back during comparison, so gid-only placeholder names
    # identify the same proposal without another metadata read here.
    tabs = {f"sheet_id:{gid}": gid for gid in sorted(gids)}
    try:
        plan = build_undo_plan(payload, spreadsheet_id=attempt[3], tabs=tabs)
    except Exception:
        raise ValueError("取り消しの記録から変更案を作成できないため，比較しません．") from None
    selected = prepare_unresolved_write(store, attempt_id, plan)
    return plan, selected


# Strong read-back evidence against the pre-send values recorded at dispatch:
# the current value differs from what was there before the send and matches
# what was approved (applied). An unchanged value is only shown, never
# recorded automatically: the send may still be processing on Google's side,
# and recording "not applied" then could allow a duplicate application.
# Anything else stays a human decision.
PRE_APPLIED_LABEL = "反映を確認（送信前の値と異なり提案値と一致）"
PRE_NOT_APPLIED_LABEL = "未反映を確認（送信前の値のまま）"


def _pre_send_map(pre_values):
    """{(sheetId, row, col): userEnteredValue} from a stored payload, or None."""
    if not isinstance(pre_values, dict) or pre_values.get("v") != 1 or not isinstance(pre_values.get("cells"), list):
        return None
    mapping = {}
    for entry in pre_values["cells"]:
        if not (
            isinstance(entry, list)
            and len(entry) == 4
            and type(entry[0]) is int
            and type(entry[1]) is int
            and type(entry[2]) is int
            and isinstance(entry[3], dict)
        ):
            return None
        key = (entry[0], entry[1], entry[2])
        if key in mapping:
            return None
        mapping[key] = entry[3]
    return mapping


def resolution_verdict(result):
    """True only when every compared operation shows the approved write landed.

    "Not applied" (still showing the pre-send value) never returns a verdict:
    a request can still be processing after its response was lost, so that
    reading alone is not strong evidence. A person decides that case, after
    confirming enough time has passed since the send.
    """
    if not result:
        return None
    statuses = [status for _number, _label, status in result]
    if all(status == PRE_APPLIED_LABEL for status in statuses):
        return True
    return None


def compare_prepared_write(plan, selected, http, *, pre_values=None):
    """Compare verified selected operations with a fetched userEnteredValue grid.

    With pre-send values, each write cell is classified against all three
    values (before the send, approved, current); without them the historical
    two-value comparison is reported and nothing is inferred.
    """
    from spsheet_get.grid_read import GridReadSpec, grid_cells, validate_grid_response
    from spsheet_write.changes import entered, observe
    from spsheet_write.plan import ReviewError
    from spsheet_write.undo import rect_bounds

    if callable(http):
        http = http()
    pre_map = _pre_send_map(pre_values)

    sheets_by_id = None
    catalog_failed = False
    results = []
    for index in selected:
        item = plan.changes[index]
        number = index + 1
        if item.get("op") != "write" or item.get("sheet") not in plan.tabs:
            results.append((number, "対象外の操作", "判定不能"))
            continue
        rows = item.get("values")
        bounds = rect_bounds(item.get("range"))
        if bounds is None or not isinstance(rows, list) or not rows or any(not isinstance(r, list) for r in rows):
            results.append((number, "値の範囲を解釈できない", "判定不能"))
            continue
        origin_row, origin_col, bottom, right = bounds
        height, width = bottom - origin_row + 1, right - origin_col + 1
        if (
            len(rows) != height
            or any(len(r) != width for r in rows)
            or height * width > 5000
            or any(
                v is not None
                and type(v) not in (str, int, float, bool)
                and not (isinstance(v, dict) and set(v) == {"formula"})
                for r in rows
                for v in r
            )
        ):
            results.append((number, item["range"], "判定不能（値または範囲が比較対象外）"))
            continue
        tab = item["sheet"]
        if sheets_by_id is None:
            try:
                catalog = observe(http, plan.spreadsheet_id)
                sheets_by_id = {sheet["properties"]["sheetId"]: sheet["properties"] for sheet in catalog["sheets"]}
            except Exception:
                sheets_by_id = {}
                catalog_failed = True
        if catalog_failed:
            results.append((number, item["range"], "判定不能（取得失敗）"))
            continue
        props = sheets_by_id.get(plan.tabs[tab], {})
        if props.get("sheetType") != "GRID":
            results.append((number, item["range"], "判定不能（タブを確認できない）"))
            continue
        title = props["title"]
        try:
            observed = observe(
                http,
                plan.spreadsheet_id,
                ranges=[f"{quote_sheet(title)}!{item['range']}"],
                cell_fields="userEnteredValue",
            )
        except Exception:
            results.append((number, item["range"], "判定不能（取得失敗）"))
            continue
        sheets = observed.get("sheets", [])
        if len(sheets) != 1 or sheets[0].get("properties", {}).get("sheetId") != plan.tabs[tab]:
            results.append((number, item["range"], "判定不能（タブを確認できない）"))
            continue
        blocks = sheets[0].get("data", [])
        if len(blocks) != 1:
            results.append((number, item["range"], "判定不能（範囲を確認できない）"))
            continue
        try:
            validate_grid_response(
                GridReadSpec(
                    plan.spreadsheet_id,
                    plan.tabs[tab],
                    title,
                    (origin_row, origin_col, origin_row + height, origin_col + width),
                    ("userEnteredValue",),
                    "management-compare",
                ),
                observed,
            )
        except ValueError:
            results.append((number, item["range"], "判定不能（取得範囲を確認できない）"))
            continue
        current_by_position = {(y, x): data.get("userEnteredValue") for y, x, data in grid_cells(sheets[0])}
        if pre_map is not None:
            gid = plan.tabs[tab]
            applied_evidence = untouched_evidence = ambiguous = missing = invalid = False
            for r in range(height):
                for c in range(width):
                    expected = rows[r][c]
                    if expected is not None:
                        try:
                            expected = entered(expected)
                        except ReviewError:
                            invalid = True
                            break
                    else:
                        expected = {}
                    before = pre_map.get((gid, origin_row + r, origin_col + c))
                    if before is None:
                        missing = True
                        break
                    current = current_by_position.get((origin_row + r + 1, origin_col + c + 1)) or {}
                    if before == {"stringValue": ""} and expected == {}:
                        # Sheets may read "" back as an empty cell, so an empty cell is no evidence that it was cleared.
                        ambiguous |= current not in (before, expected)
                    elif before == expected:
                        # Unchanged by this send either way; a third value is
                        # somebody else's edit and proves nothing.
                        ambiguous |= current != expected
                    elif current == expected:
                        applied_evidence = True
                    elif current == before and expected != {"stringValue": ""}:
                        # "" may read back as an empty cell, so only an exact
                        # read-back is applied evidence for that approval.
                        untouched_evidence = True
                    else:
                        ambiguous = True
                if missing or invalid:
                    break
            results.append(
                (
                    number,
                    item["range"],
                    "判定不能（値または範囲が比較対象外）"
                    if invalid
                    else "判定不能（送信前の値の記録にないセルがあります）"
                    if missing
                    else "判定不能（現在値が送信前・提案のどちらとも合わないセルがあります）"
                    if ambiguous
                    else "判定不能（反映と未反映の両方を示すセルがあります）"
                    if applied_evidence and untouched_evidence
                    else PRE_APPLIED_LABEL
                    if applied_evidence
                    else PRE_NOT_APPLIED_LABEL
                    if untouched_evidence
                    else "判定不能（送信前の値が提案値と同じです）",
                )
            )
            continue
        equal, invalid = True, False
        for r in range(height):
            for c in range(width):
                current = current_by_position.get((origin_row + r + 1, origin_col + c + 1))
                expected = rows[r][c]
                if expected is not None:
                    try:
                        expected = entered(expected)
                    except ReviewError:
                        invalid = True
                        break
                if current != expected:
                    equal = False
                    break
            if invalid or not equal:
                break
        results.append(
            (
                number,
                item["range"],
                "判定不能（値または範囲が比較対象外）"
                if invalid
                else "現在値と提案値が一致"
                if equal
                else "現在値と提案値が異なる",
            )
        )
    return results


def _short_id(book):
    return book if len(book) <= 14 else f"{book[:6]}…{book[-4:]}"


def _structure_summary(policy):
    mode = policy.mode("structure")
    if mode == "禁止":
        return "禁止"
    if mode == "許可":
        return "自動・含める" if policy.auto == "full" else "自動・伏せる"
    return "確認"


def _summary_from_snapshot(book, title, policy):
    allowed = sum(policy.mode(action) == "許可" for action, _, _ in policy.rules)
    denied = sum(1 for _action, mode, _until in policy.rules if mode == "禁止")
    display = f"{title}（{_short_id(book)}）" if title else book
    return {
        "book": book,
        "title": title,
        "display": display,
        "structure": _structure_summary(policy),
        "grants": f"許可 {allowed}・禁止 {denied}" if allowed or denied else "なし",
    }


def book_matches(item, query):
    """Whether a book summary passes the dashboard list filter."""
    folded = query.strip().casefold()
    if not folded:
        return True
    haystack = f"{item['title']} {item['book']} {item['structure']} {item['grants']}".casefold()
    return folded in haystack


def history_row_view(store, row, *, vetoed, titles):
    """Format one history row for the table: (attempt_id, copy_refs, values, attention)."""
    attempt_id, request_ref, proposal, book, created, _, raw_state, *_ = row
    status_text, ops = history_labels(store, row, vetoed=vetoed)
    reference = _short_id(attempt_id) + (f"　{_short_id(request_ref)}" if request_ref else "")
    copy_refs = tuple(ref for ref in (request_ref, attempt_id, proposal) if ref)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
    attention = raw_state in access.ATTEMPT_HISTORY["unresolved"]
    if attention:
        status_text = "⚠ " + status_text  # the selected row hides its warning colour
    values = (stamp, status_text, ops, reference, titles.get(book, "") or "—", book)
    return attempt_id, copy_refs, values, attention


def history_action_states(attempt_id, row, *, has_refs, comparing, undo=False):
    """Which history actions the current selection enables (True means enabled)."""
    book = row[3] if row else None
    sheet = is_spreadsheet(book)
    return {
        "open_from_hist": bool(has_refs),
        "attempt_details": bool(attempt_id),
        "copy_reference": bool(has_refs),
        "copy_book_id": sheet,
        "open_sheet": sheet,
        "review_again": bool(attempt_id and row and retry_offered(row[5], row[6], undo=undo)),
        "compare_result": bool(
            not comparing
            and attempt_id
            and row
            and row[5] == "sheets_write"
            and (
                row[6] in ("UNKNOWN", "DISPATCHING")
                or (row[6] == "HISTORY_PENDING" and len(row) > 9 and row[9] in ("applied", "none"))
            )
        ),
        "restore_veto": bool(book),
    }


def reference_kind(ref):
    """Return the human label for one generated reference value."""
    if not ref:
        return None
    folded = ref.casefold()
    if re.fullmatch(r"r-[0-9a-f]{32}", folded):
        return "依頼番号"
    if re.fullmatch(r"att-[0-9a-f]{32}", folded):
        return "履歴ID"
    if re.fullmatch(r"[0-9a-f]{64}", folded):
        return "提案参照"
    return "参照番号"


def select_copy_reference(refs, query):
    """Prefer the reference that exactly matches the search text, else the first."""
    folded = query.strip().casefold()
    return next((ref for ref in refs if ref.casefold() == folded), refs[0] if refs else None)


def copy_reference_label(refs, query=""):
    """Button caption matching the exact reference copy_reference will copy."""
    kind = reference_kind(select_copy_reference(refs, query))
    return f"{kind}をコピー" if kind else "番号をコピー"


def copy_reference_tooltip(refs, query=""):
    """Explain which reference value the copy button copies and what it is for."""
    ref = select_copy_reference(refs, query)
    kind = reference_kind(ref)
    if not ref:
        return "選択した行の番号（依頼番号・履歴ID・提案参照）をコピーします．"
    descriptions = {
        "依頼番号": "AIからの依頼に付く番号です．照合や相談時に使います．",
        "履歴ID": "この端末の履歴記録に付く番号です．",
        "提案参照": "変更案の内容を識別する値です．",
    }
    return f"{kind}（{_short_id(ref)}）をコピーします．\n{descriptions.get(kind, 'この行の参照番号です．')}"


def comparison_report(result):
    """Format compare_prepared_write output as the dialog text."""
    lines = [f"操作 {number}　{label}　{status}" for number, label, status in result]
    if resolution_verdict(result) is not None:
        lines.extend(
            (
                "",
                "送信前の値・提案値・現在値を比べました．強い証拠がそろったため，"
                "このまま記録します．自動で再送しません．",
            )
        )
    elif any(status == PRE_NOT_APPLIED_LABEL for _n, _l, status in result):
        lines.extend(
            (
                "",
                "送信前の値・提案値・現在値を比べました．未反映は自動では記録しません．"
                "「いいえ」の前に，送信から十分な時間がたっているか確認してください．",
            )
        )
    elif any(status == PRE_APPLIED_LABEL for _n, _l, status in result):
        lines.extend(
            (
                "",
                "送信前の値・提案値・現在値を比べました．すべての操作で強い証拠が"
                "そろっていないため，自動では記録しません．変更履歴も確認してください．",
            )
        )
    else:
        lines.extend(
            (
                "",
                "現在値と提案値の比較です．元の値を保存していないため，"
                "変更が適用されたかは判定できません．自動で再送しません．",
            )
        )
    return "\n".join(lines)


RESOLVED_CONCLUSIONS = {
    "verified_applied": "反映を確認済みです．再送しないでください．",
    "verified_not_applied": "反映されていないことを確認済みです．必要なら変更案を人が再確認できます．",
    "manual_review": "人が照合しています．照合が終わるまで再送しないでください．",
}
STATE_CONCLUSIONS = {
    "APPLIED": "反映されました．",
    "EXPORTED": "候補を出力しました．",
    "PUBLISHED": "共有しました．",
    "REJECTED_NOT_APPLIED": "Googleが送信を拒否しました．反映されていません．",
    "ABORTED_PRE_SEND": "送信する前に止まりました．反映されていません．",
    "DISPATCHING": "送信しましたが，反映されたか確認できていません．再送せず，照合してください．",
    "UNKNOWN": "送信しましたが，反映されたか確認できていません．再送せず，照合してください．",
    "VISIBLE_UNCONFIRMED": "共有された可能性がありますが，確認できていません．再共有せず，照合してください．",
}


def attempt_conclusion(state, effect, resolution, action=None, reason=None):
    """One sentence a person can act on, joined from the recorded state, effect and resolution."""
    if resolution in RESOLVED_CONCLUSIONS:
        return RESOLVED_CONCLUSIONS[resolution]
    if state == "DECLINED":
        return (
            "却下しました．管理画面で解除するまで，同じ依頼は止まります．"
            if reason == "vetoed"
            else "見送りました．次に依頼されれば，また確認します．"
        )
    if state == "NOOP":
        return "共有記録と一致しました．" if action == "read" else "変更はありませんでした．"
    if state == "HISTORY_PENDING":
        return (
            "反映されていませんが，記録が確定していません．再実行しないでください．"
            if effect == "none"
            else "処理は済みましたが，記録が確定していません．再実行しないでください．"
        )
    if state in ("PREPARED", "REVIEW", "READY", "PRIVATE_STAGE"):
        return "処理の途中で止まっています．"
    return STATE_CONCLUSIONS.get(state, "状態を確認できません．記録上の詳細を確認してください．")


def _summary_counts(action, selected, unselected):
    if not selected and not unselected:
        return ""
    unit = "（GASの変更）" if action == "gas" else ""
    if not selected:
        return f"件数{unit}　提案 {unselected}件・承認記録なし"
    return f"件数{unit}　提案 {selected + unselected}件（選択 {selected}件・未選択 {unselected}件）"


def short_request_ref(request_ref):
    """Short display form of a request reference ('R-' plus first 8 hex digits)."""
    if not request_ref:
        return ""
    prefix = 10 if request_ref.startswith("R-") else 8
    return f"{request_ref[:prefix]}…" if len(request_ref) > prefix else request_ref


def attempt_detail_sections(store, row):
    """Split attempt details into (human_summary, developer_details)."""
    attempt_id = row[0]
    reason = store.attempt_reason(attempt_id) if row[6] == "DECLINED" else None
    summary_lines = [
        attempt_conclusion(row[6], row[9], row[10], row[5], reason),
        "",
        f"状態　{attempt_state(row[6], row[9], row[5], reason)}",
        f"種類　{ATTEMPT_ACTIONS.get(row[5], row[5])}",
    ]
    counts = _summary_counts(row[5], row[7], row[8])
    if counts:
        summary_lines.append(counts)
    notes_plain = attempt_notes(store, attempt_id, include_codes=False).strip()
    if notes_plain:
        summary_lines.append(notes_plain)
    if row[6] == "HISTORY_PENDING" and row[9] == "none":
        summary_lines.extend(("", "送信は拒否されました．再送せず，履歴DBを確認してください．"))
    elif row[6] in RECOVERY:
        summary_lines.extend(("", RECOVERY[row[6]]))
    candidate = store.gas_candidate_intent(attempt_id)
    if candidate and candidate[3] == "INTENT":
        summary_lines.extend(("", "出力の有無と内容を照合し，再出力しないでください．"))
    else:
        receipt = store.publication_receipt(attempt_id)
        if receipt and receipt[4] == "PENDING":
            summary_lines.extend(
                ("", "すでに共有された可能性があります．再共有せず，共有先のファイルと共有記録を照合してください．")
            )

    developer = (
        f"状態　{attempt_state(row[6], row[9], row[5], reason)}（{row[6]}）\n"
        f"依頼番号　{row[1] or '未設定'}\n"
        f"履歴ID　{attempt_id}\n"
        f"提案参照　{row[2] or 'なし'}\n"
        f"種類　{labelled(ATTEMPT_ACTIONS, row[5])}"
        f"{attempt_notes(store, attempt_id, include_codes=True)}\n"
        f"{attempt_counts(row[5], row[7], row[8])}"
        f"処理結果　{labelled(EFFECTS, row[9]) if row[9] else '結果不明'}"
        + (f"\n照合結果　{labelled(RESOLUTIONS, row[10])}" if row[10] else "")
        + attempt_evidence(store, attempt_id, row[6])
    )
    return "\n".join(summary_lines), developer


def pause_banner_text(paused):
    """(banner text, pause button label) for the global pause state."""
    if paused:
        return ("自動実行は一時停止中です．許可済みの操作も毎回確認します．禁止設定は有効です．", "自動実行を再開")
    return ("自動実行は有効です．許可した操作だけを確認なしで実行します．", "自動実行を一時停止")
