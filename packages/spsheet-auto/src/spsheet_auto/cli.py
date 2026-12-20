"""Permission-first management UI and CLI entry points for spsheet-auto."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time
import webbrowser

from spsheet_core import access, extract_id, management_reads, outcome


RECOVERY = {
    "DISPATCHING": "処理が続いている可能性があります．再送せず，実行側で処理が終わったかを確認し，対象の状態を調べてください．",
    "UNKNOWN": "再送せず，依頼番号で特定し，対象の変更履歴を確認してください．",
    "HISTORY_PENDING": "履歴が確定していません．再実行せず，処理結果と保存先，履歴DBの状態を確認してください．",
    "VISIBLE_UNCONFIRMED": "すでに共有された可能性があります．再共有せず，共有先のファイルと共有記録を照合してください．",
}
# Display names for recorded codes. The code itself stays visible where people reconcile records.
ATTEMPT_STATES = {
    "DISPATCHING": "送信中・要照合", "UNKNOWN": "結果不明", "VISIBLE_UNCONFIRMED": "共有の結果不明",
    "APPLIED": "適用済み", "REJECTED_NOT_APPLIED": "送信拒否", "ABORTED_PRE_SEND": "適用前に停止",
    "NOOP": "変更なし", "DECLINED": "見送り", "EXPORTED": "候補出力済み",
    "PRIVATE_STAGE": "非公開で準備中", "READY": "共有準備済み", "PUBLISHED": "共有済み",
    "PREPARED": "準備中", "REVIEW": "確認中",
}
STANDALONE_GAS = "gas-standalone:"  # History key of a standalone script, not a spreadsheet ID.
# Unsent outcomes that `spsheet-write retry` may reopen; the engine decides again under the execution lock.
RETRYABLE_STATES = frozenset({"DECLINED", "ABORTED_PRE_SEND", "REJECTED_NOT_APPLIED", "PREPARED", "REVIEW", "READY"})


def retry_offered(action, state):
    return action in ("sheets_write", "gas") and state in RETRYABLE_STATES


ATTEMPT_ACTIONS = {"sheets_write": "Sheets変更", "pivot_create": "ピボット作成",
                   "read": "データ取得", "gas": "GAS候補", "release": "共有"}
EFFECTS = {"none": "反映なし", "applied": "適用済み", "unknown": "不明", "exported": "候補出力済み",
           "published": "共有済み", "possibly_visible": "共有された可能性あり"}
RESOLUTIONS = {"unresolved": "未照合", "verified_applied": "適用を確認済み",
               "verified_not_applied": "未適用を確認済み", "manual_review": "人が照合中"}
PHASES = {"INTENT": "出力前の記録", "EXPORTED": "出力済み", "ABORTED": "中止",
          "PENDING": "確定待ち", "CONFIRMED": "確定"}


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


def attempt_counts(selected, unselected, *, detail=False):
    if not selected and not unselected:
        return ""
    if not selected:
        # The pre-approval reservation stores (0, N), not a decision to exclude N operations.
        text = f"提案 {unselected}件・承認記録なし"
    elif detail:
        text = f"提案　{selected + unselected}件\n選択　{selected}件\n未選択　{unselected}件"
    else:
        text = f"選択{selected}件・未選択{unselected}件"
    return text + ("\n" if detail else "")


def history_labels(store, row, *, vetoed=None):
    attempt_id, _, _, _, _, action, state, selected, unselected, effect, _ = row
    if state == "DECLINED":
        if vetoed is None:
            reason = store.attempt_reason(attempt_id)
        else:
            reason = "vetoed" if attempt_id in vetoed else None
    else:
        reason = None
    count = attempt_counts(selected, unselected)
    operation = ATTEMPT_ACTIONS.get(action, "内容")
    return attempt_state(state, effect, action, reason), f"{operation}（{count}）" if count else operation


def search_history(store, query, *, status_class=None, cursor=None, limit=100):
    query = query.strip()
    folded = query.casefold()
    ref = query if query.startswith(("R-", "att-")) else (
        folded if len(folded) == 64 and all(char in "0123456789abcdef" for char in folded) else None
    )
    if ref is not None or not query:
        return store.attempt_history_page(status_class=status_class, ref=ref, cursor=cursor, limit=limit)

    titles = store.book_titles()
    vetoed = management_reads.vetoed_attempt_ids(store)

    def matches(row):
        attempt_id, request_ref, proposal, book, *_ = row
        status, operation = history_labels(store, row, vetoed=vetoed)
        text = f"{status} {operation} {titles.get(book, '')} {book} {attempt_id} {request_ref or ''} {proposal or ''}"
        return folded in text.casefold()

    return store.attempt_history_page(status_class=status_class, cursor=cursor, limit=limit, matches=matches)


def attempt_notes(store, attempt_id):
    """What a read attempt fetched and why an attempt stopped, as detail lines."""
    lines = ""
    row = store.db.execute("SELECT basis FROM publication_intents WHERE attempt_id=? AND scope='structure'",
                           (attempt_id,)).fetchone()
    if row:
        try:
            basis = json.loads(row[0])
        except (ValueError, TypeError):
            basis = None
        if isinstance(basis, dict) and basis.get("disclosure") in ("full", "limited") and type(basis.get("confirmed")) is bool:
            level = "渡す" if basis["disclosure"] == "full" else "伏せる"
            decision = "人が確認" if basis["confirmed"] else "確認なしで取得"
            if basis.get("detail_requested") is True:
                decision += "・シート名や文字も渡すよう依頼あり"
            lines += f"\n共有前のAIに渡す範囲の判断　{level}（{decision}）"
        else:
            lines += "\n共有前のAIに渡す範囲の判断　記録なし／判定不能"
    job = store.db.execute("SELECT operations FROM jobs WHERE digest=?", (attempt_id,)).fetchone()
    if job and job[0]:
        lines += f"\n内容　{job[0]}"
    selection = store.db.execute(
        "SELECT o.selected_op_ids, a.selected_count, a.state FROM attempts a "
        "JOIN reservation_owners o ON o.owner_attempt=a.attempt_id "
        "WHERE a.attempt_id=? AND a.action='sheets_write' AND a.selected_count>0", (attempt_id,))
    for encoded, count, state in selection:
        ids = json.loads(encoded)
        if len(ids) == count:
            lines += f"\n送信対象（原案番号）　{', '.join(str(int(i)+1) for i in ids)}　状態 {state}"
            break
    reason = store.attempt_reason(attempt_id)
    if reason:
        stage = store.attempt_stage(attempt_id)
        if stage in outcome.STAGES:
            lines += f"\n段階　{labelled(outcome.STAGES, stage)}"
        if reason in outcome.REASONS:
            lines += f"\n理由　{labelled(outcome.REASONS, reason)}"
    return lines


def attempt_evidence(store, attempt_id, state):
    candidate = store.gas_candidate_intent(attempt_id)
    if candidate:
        ident, digest, base, phase = candidate
        return (f"\n\nGAS候補の記録　{labelled(PHASES, phase)}\n候補ID　{ident}\n元にした版　{base}\nSHA-256　{digest}"
                + ("\n出力の有無と内容を照合し，再出力しないでください．" if phase == "INTENT" else ""))
    receipt = store.publication_receipt(attempt_id)
    if not receipt:
        return ""
    project, scope, locator, digest, phase = receipt
    if state == "PUBLISHED" and phase == "CONFIRMED":
        return (f"\n\n共有の記録　{labelled(PHASES, phase)}\n案件　{project}\n範囲　{scope}\n"
                f"保存先　{locator}\nSHA-256　{digest}")
    if phase == "PENDING":
        return f"\n\n共有の結果不明\n案件　{project}\n範囲　{scope}\n照合先　{locator}\nSHA-256　{digest}"
    return ""


def find_proposal(proposal_ref, root=Path("projects")):
    """The proposal file the AI saved under projects/*/changes whose fingerprint matches the attempt."""
    if not proposal_ref:
        return None
    from spsheet_write.changes import load_plan
    from spsheet_write.engine import fingerprint
    for path in sorted(root.glob("*/changes/*.json")):
        try:
            if fingerprint(load_plan(path)) == proposal_ref:
                return path
        except Exception:  # Drafts and unrelated JSON are simply not the proposal.
            continue
    return None


def record_resolution(store, attempt_id, current, *, applied):
    """Record what the person verified for an unknown result. Never sends anything.

    Applied keeps duplicate prevention; not applied makes the proposal re-reviewable by a person.
    """
    with access.exclusive(access.home()):
        return store.resolve_write(attempt_id, current, applied=applied)


def save_project_pseudonyms(project_name, path):
    """Generate the bundle before publishing it as a new private file."""
    from spsheet_core import projects
    from spsheet_get import cell_exports

    data = cell_exports.export_project_pseudonyms(projects.project(project_name))
    projects.write_new(Path(path), data, mode=0o600)


def history_title_updates(history_rows, row_actions, titles):
    """Only the displayed book-name column changes when metadata refreshes."""
    books = {row[0]: row[3] for row in history_rows}
    return [(iid, titles.get(books[attempt_id], "") or "—")
            for iid, (attempt_id, _refs) in row_actions.items() if attempt_id in books]


def diagnostic_text(attempt, *, version, platform_name, stage=None, reason=None):
    """Return a deliberately small diagnostic without workbook or user data."""
    if not attempt:
        return f"spsheet-auto {version}\nOS {platform_name}"
    # stage and reason are fixed codes (outcome.STAGES / REASONS), never free text.
    return (f"spsheet-auto {version}\nOS {platform_name}\n"
            f"attempt={attempt[0]}\naction={attempt[5]}\nstate={attempt[6]}\n"
            f"stage={stage or '-'}\nreason={reason or '-'}\n"
            f"effect={attempt[9] or '結果不明'}\nresolution={attempt[10] or 'unresolved'}")


class _ActiveTkProbe:
    """Check that the active Tk root responds without creating a second Tk root."""

    def __init__(self, root):
        self._root = root

    def Tk(self):
        return self

    def withdraw(self):
        if not self._root.winfo_exists():
            raise RuntimeError("window closed")

    def update_idletasks(self):
        self._root.update_idletasks()

    def destroy(self):
        pass


def run_local_environment_checks(root=None, *, checks_fn=None):
    """Run existing local environment checks without spawning a nested Tk root."""
    if checks_fn is None:
        from . import diagnostics
        checks_fn = diagnostics.checks
    kwargs = {"tk": _ActiveTkProbe(root)} if root is not None else {}
    return checks_fn(**kwargs)


def environment_check_summary(rows):
    """Format local environment diagnostics into a short badge, report text, and status."""
    items = list(rows)
    notice = "鍵，ユーザー設定，許可履歴，実シートへの接続は検査していません．"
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
    if (not attempt or attempt[5] != "sheets_write" or attempt[6] not in ("UNKNOWN", "DISPATCHING")
            or not isinstance(plan, ChangePlan) or plan.spreadsheet_id != attempt[3] or not attempt[2]):
        raise ValueError("依頼と変更案が一致しないため，比較しません．")
    # A partial-send reservation keeps the original proposal digest and operation IDs.
    owners = store.db.execute(
        "SELECT DISTINCT selected_op_ids FROM reservation_owners WHERE owner_attempt=? AND proposal_ref=?",
        (attempt_id, engine.fingerprint(plan)),
    )
    original_ids = {operation_id: index for index, operation_id in enumerate(engine.selected_op_ids(plan))}
    selections = set()
    for encoded, in owners:
        try:
            ids = json.loads(encoded)
        except (TypeError, ValueError):
            raise ValueError("送信対象を特定できないため，比較しません．") from None
        if not isinstance(ids, list) or any(type(i) is not str or i not in original_ids for i in ids):
            raise ValueError("送信対象を特定できないため，比較しません．")
        if ids and len(ids) == attempt[7] == len(set(ids)):
            selections.add(tuple(sorted(original_ids[i] for i in ids)))
    if len(selections) != 1:
        raise ValueError("送信対象を特定できないため，比較しません．")
    selected, = selections
    return selected


def compare_prepared_write(plan, selected, http):
    """Compare verified selected operations with a fetched userEnteredValue grid; never infer success."""
    import re

    from spsheet_core import column_number
    from spsheet_get.grid_read import GridReadSpec, validate_grid_response
    from spsheet_write.changes import entered, observe
    from spsheet_write.plan import ReviewError

    if callable(http):
        http = http()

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
        match = re.fullmatch(
            r"([A-Z]{1,3})([1-9][0-9]*)(?::([A-Z]{1,3})([1-9][0-9]*))?",
            item.get("range", ""),
        )
        if not match or not isinstance(rows, list) or not rows or any(not isinstance(r, list) for r in rows):
            results.append((number, "値の範囲を解釈できない", "判定不能"))
            continue
        left, top, right, bottom = match.groups()
        width = column_number(right or left) - column_number(left) + 1
        height = int(bottom or top) - int(top) + 1
        if (len(rows) != height or any(len(r) != width for r in rows)
                or height * width > 5000
                or any(v is not None and type(v) not in (str, int, float, bool)
                       and not (isinstance(v, dict) and set(v) == {"formula"})
                       for r in rows for v in r)):
            results.append((number, item["range"], "判定不能（値または範囲が比較対象外）"))
            continue
        tab = item["sheet"]
        if sheets_by_id is None:
            try:
                catalog = observe(http, plan.spreadsheet_id)
                sheets_by_id = {sheet["properties"]["sheetId"]: sheet["properties"]
                                for sheet in catalog["sheets"]}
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
            escaped_tab = title.replace("'", "''")
            observed = observe(http, plan.spreadsheet_id,
                               ranges=[f"'{escaped_tab}'!{item['range']}"],
                               cell_fields="userEnteredValue")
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
        block = blocks[0]
        start_row, start_col = block.get("startRow", 0), block.get("startColumn", 0)
        origin_row, origin_col = int(top) - 1, column_number(left) - 1
        try:
            validate_grid_response(
                GridReadSpec(plan.spreadsheet_id, plan.tabs[tab], title,
                             (origin_row, origin_col, origin_row + height, origin_col + width),
                             ("userEnteredValue",), "management-compare"),
                observed,
            )
        except ValueError:
            results.append((number, item["range"], "判定不能（取得範囲を確認できない）"))
            continue
        row_data = block.get("rowData", [])
        equal, invalid = True, False
        for r in range(height):
            response_row = r + origin_row - start_row
            response_values = (row_data[response_row].get("values", [])
                               if 0 <= response_row < len(row_data) else [])
            for c in range(width):
                response_col = c + origin_col - start_col
                current = (response_values[response_col].get("userEnteredValue")
                           if 0 <= response_col < len(response_values) else None)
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
        results.append((number, item["range"],
                        "判定不能（値または範囲が比較対象外）" if invalid else
                        "現在値と提案値が一致" if equal else "現在値と提案値が異なる"))
    return results


def compare_unresolved_write(store, attempt_id, plan, http):
    """Compare selected set-value cells with a fetched userEnteredValue grid; never infer success."""
    selected = prepare_unresolved_write(store, attempt_id, plan)
    return compare_prepared_write(plan, selected, http)


def managed_books(store):
    return sorted({row[0] for row in store.db.execute(
        "SELECT book FROM books UNION SELECT book FROM jobs UNION SELECT book FROM rules "
        "UNION SELECT book FROM headers UNION SELECT book FROM appends "
        "UNION SELECT book FROM disclosures UNION SELECT book FROM managed"
        " UNION SELECT book FROM attempts"
    )})


def _short_id(book):
    return book if len(book) <= 14 else f"{book[:6]}…{book[-4:]}"


def _summary_from_snapshot(book, title, policy):
    allowed = sum(policy.mode(action) == "許可" for action, _, _ in policy.rules)
    denied = sum(1 for _action, mode, _until in policy.rules if mode == "禁止")
    limit = "渡す" if policy.ceiling == "full" else "伏せる"
    auto = "渡す" if policy.auto == "full" else "伏せる"
    display = f"{title}（{_short_id(book)}）" if title else book
    return {"book": book, "title": title, "display": display, "limit": limit,
            "auto": auto, "grants": f"{allowed} / {denied}"}


def _book_summary(store, book, titles):
    return _summary_from_snapshot(book, titles.get(book, ""), store.snapshot_policy(book))


def dashboard(store, *, auto_fetch=True):
    import tkinter as tk
    from tkinter import messagebox, ttk

    from spsheet_core import access_scopes, permissions, review_style as ui
    from spsheet_core.review_style import ThreadWorker

    root = tk.Tk()
    root.title("spsheet  |  許可の管理")
    ui.configure(root)
    # fit_window caps both sizes to the screen, so a small or scaled display still fits.
    ui.fit_window(root, 1120, 720, min_width=900, min_height=560)

    outer = ttk.Frame(root, padding=(16, 12))
    outer.pack(fill="both", expand=True)

    # Bottom bar packed first so buttons remain visible at minimum window size.
    footer = ttk.Frame(outer)
    footer.pack(side="bottom", fill="x", pady=(8, 0))
    ui.divider(outer, side="bottom", pady=(6, 0))

    pause_button = ttk.Button(footer, text="自動実行を一時停止")
    pause_button.pack(side="left")
    refresh_button = ttk.Button(footer, text="最新の状態に更新")
    refresh_button.pack(side="left", padx=(6, 0))
    footer_status = tk.StringVar(root, value="この画面を閉じても設定は維持されます．")
    ttk.Label(footer, textvariable=footer_status, style="Hint.TLabel").pack(side="left", padx=12)
    close_button = ttk.Button(footer, text="閉じる")
    close_button.pack(side="right")

    # Top header & global pause banner
    top = ttk.Frame(outer)
    top.pack(fill="x", pady=(0, 8))
    ttk.Label(top, text="許可の管理", style="Title.TLabel").pack(side="left")
    env_check_button = ttk.Button(top, text="動作環境を確認")
    env_check_button.pack(side="right")
    env_status = tk.StringVar(root)
    env_status_label = ttk.Label(top, name="env_status", textvariable=env_status, style="Hint.TLabel", padding=(6, 3))

    banner = ttk.Frame(outer, style="Card.TFrame", padding=(10, 6))
    banner.pack(fill="x", pady=(0, 10))
    pause_var = tk.StringVar(root)
    pause_label = ttk.Label(banner, textvariable=pause_var, style="Card.TLabel")
    pause_label.pack(side="left", fill="x", expand=True)

    notebook = ttk.Notebook(outer, name="dashboard_tabs")
    notebook.pack(fill="both", expand=True)
    from spsheet_core import projects
    from spsheet_get import cell_exports
    from tkinter import filedialog

    names_tab = ttk.Frame(notebook, name="tab_names", padding=16)
    ttk.Label(names_tab, text="案件の仮名生成情報を移出・取り込みます．ファイルを共有できる人は，元の値から仮名を照合できる可能性があります．",
              wraplength=800, style="Hint.TLabel").pack(anchor="w", pady=(0, 10))
    project_name = tk.StringVar(root)
    project_row = ttk.Frame(names_tab)
    project_row.pack(fill="x")
    ttk.Label(project_row, text="案件").pack(side="left")
    project_box = ttk.Entry(project_row, textvariable=project_name)
    project_box.pack(side="left", fill="x", expand=True, padx=8)

    def export_names():
        if not project_name.get():
            return
        path = filedialog.asksaveasfilename(parent=root, title="仮名生成情報を保存",
                                            defaultextension=".json", filetypes=[("JSON", "*.json")])
        if path:
            try:
                save_project_pseudonyms(project_name.get(), path)
            except FileExistsError:
                messagebox.showerror("保存できません", "同名のファイルがあります．別の名前を指定してください．", parent=root)
            except (OSError, ValueError) as exc:
                messagebox.showerror("保存できません", str(exc), parent=root)

    def import_names():
        if not project_name.get():
            return
        path = filedialog.askopenfilename(parent=root, title="仮名生成情報を選択",
                                          filetypes=[("JSON", "*.json")])
        if path:
            try:
                max_bytes = 16 * 1024 * 1024
                with open(path, "rb") as stream:
                    raw = stream.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError("ファイルが大きすぎます（上限16MB）．")
                cell_exports.import_project_pseudonyms(projects.project(project_name.get()), raw)
            except (OSError, ValueError) as exc:
                messagebox.showerror("取り込めません", str(exc), parent=root)
            else:
                messagebox.showinfo("取り込みました", "案件の仮名生成情報を取り込みました．", parent=root)

    actions = ttk.Frame(names_tab)
    actions.pack(anchor="w", pady=10)
    ttk.Button(actions, text="ファイルに書き出す", command=export_names).pack(side="left")
    ttk.Button(actions, text="ファイルから取り込む", command=import_names).pack(side="left", padx=8)

    # --- Tab 1: Permissions & Disclosure (primary view) ---
    perm_tab = ttk.Frame(notebook, name="tab_permissions", padding=(0, 8, 0, 0))
    notebook.add(perm_tab, text="  許可の管理  ")

    # Add / register bar
    add_bar = ttk.Frame(perm_tab)
    add_bar.pack(fill="x", pady=(0, 8))
    ttk.Label(add_bar, text="対象ファイルを追加", style="Strong.TLabel").pack(side="left")
    add_var = tk.StringVar(root)
    add_entry = ttk.Entry(add_bar, name="add_entry", textvariable=add_var)
    add_entry.pack(side="left", fill="x", expand=True, padx=(8, 6))
    add_button = ttk.Button(add_bar, text="追加して開く", style="Soft.TButton")
    add_button.pack(side="left")
    ttk.Label(add_bar, text="URL または ID を貼り付け", style="Hint.TLabel").pack(side="left", padx=(8, 0))

    paned = ttk.Frame(perm_tab)
    paned.pack(fill="both", expand=True)

    # Left pane: registered spreadsheets list
    left = ttk.Frame(paned, padding=(0, 0, 12, 0))
    filter_row = ttk.Frame(left)
    filter_row.pack(fill="x", pady=(0, 6))
    ttk.Label(filter_row, text="絞り込み", style="Hint.TLabel").pack(side="left")
    book_filter = tk.StringVar(root)
    ttk.Entry(filter_row, name="book_filter", textvariable=book_filter).pack(side="left", fill="x", expand=True, padx=(6, 0))

    def table(parent, columns, minwidth, *, name=None):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        options = {} if name is None else {"name": name}
        tree = ttk.Treeview(frame, columns=tuple(row[0] for row in columns), show="headings", selectmode="browse",
                            **options)
        for name, heading, width, stretch in columns:
            tree.heading(name, text=heading, anchor="w")
            tree.column(name, width=width, minwidth=minwidth, stretch=stretch)
        ui.scroll_when_needed(tree)
        ui.scroll_when_needed(tree, "x")
        tree.pack(side="left", fill="both", expand=True)
        return tree

    book_table = table(left, (
        ("target", "ファイル名 / ID", 150, True),
        ("limit", "渡せる範囲の上限", 120, False),
        ("auto", "確認なしで取得", 105, False),
        ("grants", "許可/禁止", 72, False),
    ), minwidth=44, name="book_table")

    # Right pane: inline permission editor for the selected spreadsheet
    right = ttk.Frame(paned, padding=(12, 0, 0, 0))
    meta_bar = ttk.Frame(right)
    meta_bar.pack(fill="x", pady=(0, 6))
    meta_status = tk.StringVar(root, value="左の一覧から対象ファイルを選ぶか，上でURL・IDを追加してください．")
    ttk.Label(meta_bar, textvariable=meta_status, style="Hint.TLabel").pack(side="left", fill="x", expand=True)
    fetch_meta_button = ttk.Button(meta_bar, text="ファイル名・タブを再取得", state="disabled")
    fetch_meta_button.pack(side="right")

    def copy_book_of_editor():
        if state["selected_book"]:
            root.clipboard_clear()
            root.clipboard_append(state["selected_book"])
            meta_status.set("スプレッドシートIDをコピーしました．")

    def open_book_of_editor():
        book = state["selected_book"]
        if book and not book.startswith(STANDALONE_GAS):
            webbrowser.open(f"https://docs.google.com/spreadsheets/d/{book}/edit")

    veto_from_files = ttk.Button(meta_bar, text="このファイルの却下")
    veto_from_files.pack(side="right", padx=(0, 6))
    ttk.Button(meta_bar, text="ブラウザで開く", command=open_book_of_editor).pack(side="right", padx=(0, 6))
    ttk.Button(meta_bar, text="ファイルIDをコピー", command=copy_book_of_editor).pack(side="right", padx=(0, 6))

    editor_host = ttk.Frame(right)
    editor_host.pack(fill="both", expand=True)
    # Tk's ttk.PanedWindow orientation is immutable. Keep both drafts alive on resize.
    compact_panes = None

    def fit_management_panes(event):
        nonlocal compact_panes
        compact = event.width < 900
        if compact == compact_panes:
            return
        compact_panes = compact
        paned.columnconfigure(0, weight=1 if compact else 2)
        paned.columnconfigure(1, weight=0 if compact else 3)
        paned.rowconfigure(0, weight=1, uniform="rows" if compact else "")
        paned.rowconfigure(1, weight=2 if compact else 0, uniform="rows" if compact else "")
        left.grid(row=0, column=0, sticky="nsew")
        right.grid(row=int(compact), column=int(not compact), sticky="nsew")

    paned.bind("<Configure>", fit_management_panes, add="+")

    # --- Tab 2: Execution History (independent view) ---
    hist_tab = ttk.Frame(notebook, name="tab_history", padding=(0, 8, 0, 0))
    notebook.add(hist_tab, text="  依頼の記録  ")
    notebook.add(names_tab, text="  仮名の共有  ")

    hist_bar = ttk.Frame(hist_tab)
    hist_bar.pack(fill="x", pady=(0, 6))
    ttk.Label(hist_bar, text="検索", style="Hint.TLabel").pack(side="left")
    hist_filter = tk.StringVar(root)
    ttk.Entry(hist_bar, name="history_filter", textvariable=hist_filter, width=28).pack(side="left", padx=(6, 10))
    ttk.Label(hist_bar, text="結果", style="Hint.TLabel").pack(side="left")
    hist_status_filter = tk.StringVar(root, value="すべて")
    hist_status_combo = ttk.Combobox(
        hist_bar, textvariable=hist_status_filter, state="readonly", width=16,
        values=("すべて", "取得・適用", "見送り・禁止・停止", "結果不明・失敗"),
    )
    hist_status_combo.pack(side="left", padx=(6, 0))
    hist_actions = ttk.Frame(hist_tab)
    hist_actions.pack(fill="x", pady=(0, 8))
    hist_refs = ttk.Frame(hist_actions)
    hist_refs.pack(fill="x")
    hist_recovery = ttk.Frame(hist_actions)
    hist_recovery.pack(fill="x", pady=(6, 0))
    history_more = ttk.Button(hist_bar, text="さらに読み込む")
    history_more.pack(side="right", padx=(6, 0))
    copy_diagnostic = ttk.Button(hist_bar, text="診断情報をコピー")
    copy_diagnostic.pack(side="right", padx=(6, 0))
    attempt_details = ttk.Button(hist_refs, text="依頼の詳細", state="disabled")
    attempt_details.pack(side="left")
    open_from_hist = ttk.Button(hist_refs, text="選択したファイルの権限を開く", style="Soft.TButton", state="disabled")
    open_from_hist.pack(side="left", padx=(6, 0))
    open_sheet = ttk.Button(hist_refs, text="シートを開く", style="Soft.TButton", state="disabled")
    open_sheet.pack(side="left", padx=(6, 0))
    copy_reference = ttk.Button(hist_refs, text="依頼番号をコピー", state="disabled")
    copy_reference.pack(side="right")
    copy_book_id = ttk.Button(hist_refs, text="IDをコピー", state="disabled")
    copy_book_id.pack(side="right", padx=(0, 6))
    ttk.Label(hist_recovery, text="復旧・照合", style="Hint.TLabel").pack(side="left", padx=(0, 8))
    review_again = ttk.Button(hist_recovery, text="変更案を人が再確認", style="Soft.TButton", state="disabled")
    review_again.pack(side="left")
    compare_result = ttk.Button(hist_recovery, text="現在値と提案を照合", state="disabled")
    compare_result.pack(side="left", padx=(6, 0))
    restore_veto = ttk.Button(hist_recovery, text="却下を解除", state="disabled")
    restore_veto.pack(side="left", padx=(6, 0))

    hist_table = table(hist_tab, (
        ("date", "日時", 150, False),
        ("status", "結果", 125, False),
        ("ops", "内容", 165, True),
        ("reference", "依頼番号", 185, True),
        ("name", "ファイル名", 155, True),
        ("id", "スプレッドシートID", 190, True),
    ), minwidth=80, name="history_table")
    # IDs and reference numbers stay in the row (copy, details) but not in the default view.
    hist_table.configure(displaycolumns=("date", "status", "ops", "name"))
    hist_table.tag_configure("attention", foreground=ui.DANGER_FG, background=ui.DANGER_BG)

    state = {"selected_book": None, "switching_book": False, "editor": None, "summaries": [],
             "comparing": False}
    history_rows, row_actions = [], {}
    tabs_cache, fetching, failed = {}, set(), set()
    meta_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    compare_worker = ThreadWorker(root, interval_ms=80, serialize=False)

    def fetch_metadata(book, *, force=False):
        if not book or book in fetching:
            return
        if not force and book in tabs_cache:
            if state["selected_book"] == book:
                meta_status.set(f"{len(tabs_cache[book])}個のタブを読み込みました．")
                fetch_meta_button.configure(state="normal")
            return
        if not force and book in failed:
            return
        fetching.add(book)
        if state["selected_book"] == book:
            meta_status.set("Googleからファイル名とタブ一覧を読み込んでいます…")
            fetch_meta_button.configure(state="disabled")

        def done(result, error):
            fetching.discard(book)
            if error is not None:
                title, tabs = "", None
            else:
                title, tabs = result
            if tabs is None:
                failed.add(book)
                if state["selected_book"] == book:
                    meta_status.set("ファイル名・タブの取得に失敗しました．接続と共有権限を確認して再取得してください．")
                    fetch_meta_button.configure(state="normal")
                return
            failed.discard(book)
            tabs_cache[book] = tabs
            if title:
                try:
                    store.set_book_title(book, title)
                except sqlite3.Error:
                    pass
            if state["selected_book"] == book:
                meta_status.set(f"{len(tabs)}個のタブを読み込みました．")
                fetch_meta_button.configure(state="normal")
                if state["editor"] is not None:
                    state["editor"].update_cached_tabs(tabs, title=title)
            refresh_lists_only()

        meta_worker.submit(lambda: access_scopes.fetch_book_info(book), done)

    def apply_editor_save(book, payload):
        try:
            result = store.apply_draft(book, payload)
        except (ValueError, OverflowError, sqlite3.Error):
            messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
            return False
        editor = state["editor"]
        if isinstance(result, (access.PolicyConflict, access.PolicyExpired)):
            expired = isinstance(result, access.PolicyExpired)
            if editor is not None and editor.book == book:
                editor.show_conflict(result.current, expired=expired)
            footer_status.set("期限が切れた許可を含むため保存していません．" if expired
                              else "編集中に設定が変わったため保存していません．")
            return False
        footer_status.set(f"設定を保存しました（{store.book_title(book) or _short_id(book)}）")
        if editor is not None and editor.book == book:
            editor.reset_draft()
        refresh_lists_only()
        return True

    def ask_draft_action(reason):
        dialog = tk.Toplevel(root, name="unsaved_dialog")
        dialog.title("未保存の変更")
        dialog.transient(root)
        dialog.resizable(False, False)
        ui.fit_window(dialog, 480, 180, min_width=440, min_height=160)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"権限設定に未保存の変更があります．\n{reason}の前に，変更を保存するか破棄してください．",
                  justify="left").pack(anchor="w", fill="x", expand=True)
        # Closing the dialog in any way keeps the draft and returns to editing.
        result = ["continue"]
        buttons = ttk.Frame(body)
        buttons.pack(side="bottom", fill="x", pady=(14, 0))
        back = None
        for label, value, style, side in (("編集に戻る", "continue", "TButton", "left"),
                                          ("保存", "save", "Primary.TButton", "right"),
                                          ("変更を破棄", "discard", "TButton", "right")):
            button = ttk.Button(buttons, text=label, style=style,
                                command=lambda v=value: (result.__setitem__(0, v), dialog.destroy()))
            button.pack(side=side, padx=(0, 0) if side == "left" else (6, 0))
            back = back or button
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.bind("<Escape>", lambda _e: dialog.destroy())
        back.focus_set()
        dialog.grab_set()
        dialog.wait_window()
        return result[0]

    def resolve_editor_draft(reason):
        editor = state["editor"]
        if editor is None or not editor.is_dirty():
            return True
        choice = ask_draft_action(reason)
        if choice == "continue":
            return False
        if choice == "save":
            return editor.save() is not False
        editor.reset_draft()
        return True

    def open_book(book, *, force=False):
        if not book:
            return
        if state["switching_book"]:
            return
        editor = state["editor"]
        if not force and editor is not None and editor.book != book and editor.is_dirty():
            state["switching_book"] = True
            try:
                if not resolve_editor_draft("対象ファイルの切り替え"):
                    if state["selected_book"]:
                        book_table.selection_set(state["selected_book"])
                    return
            finally:
                state["switching_book"] = False
        state["selected_book"] = book
        if book in book_table.get_children(""):
            book_table.selection_set(book)
            book_table.see(book)
        for child in editor_host.winfo_children():
            child.destroy()
        tabs = tabs_cache.get(book)

        def on_tabs(loaded):
            tabs_cache[book] = list(loaded)
            if state["selected_book"] == book:
                meta_status.set(f"{len(loaded)}個のタブを読み込みました．")

        editor = permissions.PermissionEditor(
            editor_host, book, {}, store=store, cached_tabs=tabs,
            on_tabs_loaded=on_tabs,
            on_saved=lambda payload, b=book: apply_editor_save(b, payload),
            embedded=True, confirm_before_save=False, auto_load_scopes=auto_fetch,
        )
        editor.pack(fill="both", expand=True)
        state["editor"] = editor
        fetch_meta_button.configure(state="normal")
        if tabs is not None:
            meta_status.set(f"{len(tabs)}個のタブを読み込みました．")
        elif auto_fetch:
            fetch_metadata(book)
        else:
            meta_status.set("ファイル名・タブ情報は未取得です．")

    def render_book_list():
        query = book_filter.get().strip().casefold()
        selected = state["selected_book"]
        book_table.delete(*book_table.get_children())
        visible_ids = []
        for item in state["summaries"]:
            haystack = f"{item['title']} {item['book']} {item['limit']} {item['auto']}".casefold()
            if query and query not in haystack:
                continue
            book_table.insert(
                "", "end", iid=item["book"],
                values=(item["display"], item["limit"], item["auto"], item["grants"]),
            )
            visible_ids.append(item["book"])
        if selected and selected in visible_ids:
            book_table.selection_set(selected)
            book_table.see(selected)
        elif visible_ids and selected is None:
            book_table.selection_set(visible_ids[0])
            open_book(visible_ids[0])
        elif not visible_ids and state["selected_book"] is None:
            for child in editor_host.winfo_children():
                child.destroy()
            state["editor"] = None
            ttk.Label(
                editor_host,
                text="登録済みのスプレッドシートはありません．\n上の欄にURLかIDを入力し，「追加して開く」を押してください．取得や変更を依頼したファイルもここに表示されます．",
                style="Hint.TLabel", wraplength=480, justify="left",
            ).pack(anchor="nw", pady=16)

    def render_history():
        titles = store.book_titles()
        vetoed = management_reads.vetoed_attempt_ids(store)
        hist_table.delete(*hist_table.get_children())
        row_actions.clear()
        for row in history_rows:
            attempt_id, request_ref, proposal, book, created, _, raw_state, *_ = row
            status_text, ops = history_labels(store, row, vetoed=vetoed)
            reference = _short_id(attempt_id) + (f"　{_short_id(request_ref)}" if request_ref else "")
            copy_refs = tuple(ref for ref in (request_ref, attempt_id, proposal) if ref)
            title = titles.get(book, "")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
            attention = raw_state in access.ATTEMPT_HISTORY["unresolved"]
            iid = hist_table.insert("", "end", values=(stamp, status_text, ops, reference, title or "—", book),
                                    tags=("attention",) if attention else ())
            row_actions[iid] = (attempt_id, copy_refs)
        on_hist_select()

    def update_history_titles(titles):
        for iid, title in history_title_updates(history_rows, row_actions, titles):
            if hist_table.exists(iid):
                hist_table.set(iid, "name", title)

    def refresh_lists_only():
        try:
            snapshot = management_reads.overview(store)
            state["summaries"] = [
                _summary_from_snapshot(book, snapshot.titles.get(book, ""), snapshot.policies[book])
                for book in snapshot.books
            ]
        except sqlite3.Error:
            return
        render_book_list()
        update_history_titles(snapshot.titles)

    def load_history_page(*, reset=False):
        if reset:
            history_rows.clear()
        category = {"取得・適用": "applied", "見送り・禁止・停止": "failure",
                    "結果不明・失敗": "unresolved_or_failure"}.get(hist_status_filter.get())
        cursor = (history_rows[-1][4], history_rows[-1][0]) if history_rows else None
        rows = search_history(store, hist_filter.get(), status_class=category, cursor=cursor)
        history_rows.extend(rows)
        more = len(rows) == 100
        history_more.configure(state="normal" if more else "disabled")
        render_history()

    def refresh(*, select_book=None):
        if not resolve_editor_draft("最新の状態への更新"):
            return
        try:
            snapshot = management_reads.overview(store)
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        ids, titles, is_paused = snapshot.books, snapshot.titles, snapshot.paused
        state["summaries"] = [
            _summary_from_snapshot(book, titles.get(book, ""), snapshot.policies[book])
            for book in ids
        ]
        if is_paused:
            banner.configure(style="Warn.TFrame")
            pause_label.configure(style="WarnStrong.TLabel")
            pause_var.set("自動実行は一時停止中です．許可済みの操作も毎回確認します．禁止設定は有効です．")
            pause_button.configure(text="自動実行を再開")
        else:
            banner.configure(style="Card.TFrame")
            pause_label.configure(style="Card.TLabel")
            pause_var.set("自動実行は有効です．許可した操作だけを確認なしで実行します．")
            pause_button.configure(text="自動実行を一時停止")

        target = select_book or state["selected_book"]
        if target not in ids:
            target = ids[0] if ids else None
        state["selected_book"] = target
        render_book_list()
        if target:
            open_book(target, force=True)
        load_history_page(reset=True)

    def on_book_select(_event=None):
        if state["switching_book"]:
            return
        sel = book_table.selection()
        if sel:
            book = sel[0]
            if book != state["selected_book"]:
                open_book(book)

    def add_book(_event=None):
        raw = add_var.get().strip()
        book_id = extract_id(raw)
        if not book_id:
            messagebox.showerror(
                "形式を確認してください",
                "スプレッドシートのURL（/spreadsheets/d/…）またはIDを入力してください．",
                parent=root,
            )
            return
        try:
            store.register_book(book_id)
        except sqlite3.Error:
            messagebox.showerror("登録できません", "保存先を確認してください．", parent=root)
            return
        add_var.set("")
        book_filter.set("")
        failed.discard(book_id)
        footer_status.set(f"対象ファイルを登録しました（{_short_id(book_id)}）")
        refresh(select_book=book_id)
        if auto_fetch:
            fetch_metadata(book_id, force=True)

    def selected_history():
        sel = hist_table.selection()
        return row_actions.get(sel[0], (None, ())) if sel else (None, ())

    def on_hist_select(_event=None):
        attempt_id, refs = selected_history()
        selected_row = next((row for row in history_rows if row[0] == attempt_id), None)
        book = selected_row[3] if selected_row else None
        open_from_hist.configure(state="normal" if refs else "disabled")
        attempt_details.configure(state="normal" if attempt_id else "disabled")
        copy_reference.configure(state="normal" if refs else "disabled")
        sheet = book if book and not book.startswith(STANDALONE_GAS) else None
        copy_book_id.configure(state="normal" if sheet else "disabled")
        open_sheet.configure(state="normal" if sheet else "disabled")
        review_again.configure(state="normal" if attempt_id and selected_row
                                and retry_offered(selected_row[5], selected_row[6]) else "disabled")
        compare_result.configure(state="normal" if not state["comparing"] and attempt_id and selected_row
                                 and selected_row[5] == "sheets_write"
                                 and selected_row[6] in ("UNKNOWN", "DISPATCHING") else "disabled")
        restore_veto.configure(state="normal" if book else "disabled")

    def copy_selected_book_id():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        if row:
            root.clipboard_clear()
            root.clipboard_append(row[3])
            footer_status.set("スプレッドシートIDをコピーしました．")

    def open_selected_sheet():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        if row and row[3] and not row[3].startswith(STANDALONE_GAS):
            webbrowser.open(f"https://docs.google.com/spreadsheets/d/{row[3]}/edit")

    def copy_selected_diagnostic():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        try:
            from importlib.metadata import version
            app_version = version("spsheet-auto")
        except Exception:
            app_version = "unknown"
        report = diagnostic_text(row, version=app_version, platform_name=sys.platform,
                                 stage=row and store.attempt_stage(attempt_id),
                                 reason=row and store.attempt_reason(attempt_id))
        root.clipboard_clear()
        root.clipboard_append(report)
        footer_status.set("シート内容やファイルパスを含まない診断情報をコピーしました．")

    def review_selected_proposal():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row:
            return
        path = find_proposal(row[2]) or filedialog.askopenfilename(
            parent=root, title="人が再確認する変更案を選択",
            filetypes=[("JSON", "*.json"), ("すべてのファイル", "*.*")])
        if not path:
            return
        # The retry opens its own Tk root and loop; hide this one so it cannot be re-entered or closed meanwhile.
        root.withdraw()
        try:
            from spsheet_write.cli import main as write_main
            if not row[2]:
                raise ValueError("元の変更案を特定できません．")
            result = write_main(["retry", str(path)], expected_ref=row[2])
        except SystemExit as exc:  # argparse refuses an unreadable or invalid file this way.
            result = exc.code if type(exc.code) is int else 1
        except Exception as exc:
            result = exc
        finally:
            root.deiconify()
        if isinstance(result, Exception):
            messagebox.showerror("再確認できません", f"変更案を再確認できませんでした．\n{type(result).__name__}", parent=root)
            return
        footer_status.set("変更案の再確認が終わりました．結果は「依頼の記録」で確認してください．" if result == 0
                          else "変更の適用や候補の出力を確認できません．再送せず「依頼の記録」で結果を確認してください．")
        load_history_page(reset=True)

    def compare_selected_proposal():
        if state["comparing"]:
            return
        attempt_id, _ = selected_history()
        if not attempt_id:
            return
        attempt = store.attempt(attempt_id)
        path = find_proposal(attempt[2] if attempt else None) or filedialog.askopenfilename(
            parent=root, title="照合する元の変更案を選択",
            filetypes=[("JSON", "*.json"), ("すべてのファイル", "*.*")])
        if not path:
            return
        try:
            from spsheet_write.changes import load_plan
            plan = load_plan(Path(path))
            selected = prepare_unresolved_write(store, attempt_id, plan)
        except Exception as exc:
            messagebox.showerror("照合できません", f"変更案を照合できませんでした（{type(exc).__name__}）．", parent=root)
            return
        state["comparing"] = True
        compare_result.configure(state="disabled")
        footer_status.set("現在値と提案を照合しています…")

        def finish_comparison(result, error):
            state["comparing"] = False
            try:
                if error is not None:
                    footer_status.set("変更案を照合できませんでした．")
                    messagebox.showerror("照合できません",
                                         f"変更案を照合できませんでした（{type(error).__name__}）．", parent=root)
                    return
                lines = [f"操作 {number}　{label}　{status}" for number, label, status in result]
                lines.extend(("", "現在値と提案値の比較です．元の値を保存していないため，"
                              "変更が適用されたかは判定できません．自動で再送しません．"))
                messagebox.showinfo("現在値と提案値の照合", "\n".join(lines), parent=root)
                footer_status.set("現在値と提案の照合が終わりました．")
                row = store.attempt(attempt_id)
                if not row or row[6] not in ("UNKNOWN", "DISPATCHING"):
                    return
                answer = messagebox.askyesnocancel(
                    "照合結果を記録",
                    "スプレッドシートの変更履歴で確かめた結果を記録します．送信や再送はしません．\n\n"
                    "はい　　　：適用されていた\nいいえ　　：適用されていなかった（人が再確認できるようになります）\n"
                    "キャンセル：記録しない", parent=root, default="cancel")
                if answer is None:
                    return
                try:
                    recorded = record_resolution(store, attempt_id, row[6], applied=answer)
                except access.Busy:
                    messagebox.showerror("記録できません", "別の依頼を処理中です．終了後に再度照合してください．", parent=root)
                    return
                except (OSError, ValueError, sqlite3.Error):
                    messagebox.showerror("記録できません", "実行ロックと履歴の保存先を確認してください．", parent=root)
                    return
                if not recorded:
                    messagebox.showerror("記録できません", "状態が変わりました．履歴を読み込み直してください．", parent=root)
                load_history_page(reset=True)
            finally:
                on_hist_select()

        def work():
            from spsheet_core import google
            return compare_prepared_write(plan, selected, lambda: google.reader().http_client)

        compare_worker.submit(work, finish_comparison)

    def manage_vetoes():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        # From the permissions tab the selected file is used; from history, the selected row's file.
        if notebook.select() == str(hist_tab):
            book = row[3] if row else None
        else:
            book = state["selected_book"]
        if not book:
            return
        try:
            vetoes = store.list_vetoes(book)
            labels = store.veto_labels(book)
        except (sqlite3.Error, ValueError):
            messagebox.showerror("却下の記録を読み込めません", "履歴DBを確認してください．", parent=root)
            return
        if not vetoes:
            messagebox.showinfo("却下の解除", "このファイルに解除できる却下はありません．", parent=root)
            return
        title = store.book_title(book)
        book_label = f"{title}（{book}）" if title else book
        dialog = tk.Toplevel(root, name="veto_dialog")
        dialog.title("却下の解除")
        dialog.transient(root)
        ui.fit_window(dialog, 560, 360, min_width=440, min_height=260)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"対象　{book_label}\n解除すると，同じ内容の取得や変更案を次回から再確認できます．\n項目を選び，対象を確かめてください．",
                  style="Hint.TLabel", justify="left").pack(anchor="w", pady=(0, 8))
        tree = ttk.Treeview(body, columns=("digest", "created"), show="headings", selectmode="browse")
        tree.heading("digest", text="却下した項目")
        tree.heading("created", text="日時")
        tree.column("digest", width=350)
        tree.column("created", width=140)
        tree.pack(fill="both", expand=True)
        for digest, created in vetoes:
            tree.insert("", "end", iid=digest, values=(labels.get(digest, f"記録なし（{digest[:12]}）"), time.strftime("%Y-%m-%d %H:%M", time.localtime(created))))
        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(10, 0))
        ttk.Button(buttons, text="閉じる", command=dialog.destroy).pack(side="right")

        def restore():
            selected = tree.selection()
            if not selected:
                return
            digest = selected[0]
            is_read = digest.startswith("read:")
            after = "再依頼" if is_read else "再送"
            if not messagebox.askyesno(
                "却下を解除",
                f"この却下を解除しますか？\n対象：{book_label}\n{labels.get(digest, digest)}\n\n解除後は人の確認を経て{after}できます．",
                parent=dialog, default="no",
            ):
                return
            try:
                with access.exclusive(access.home()):
                    restored = store.restore_veto(book, digest)
            except access.Busy:
                messagebox.showerror("解除できません", "別の依頼を処理中です．終了後に再度お試しください．", parent=dialog)
                return
            except (OSError, sqlite3.Error, ValueError):
                messagebox.showerror("解除できません", "実行ロックと履歴DBを確認してください．", parent=dialog)
                return
            if restored:
                tree.delete(digest)
                footer_status.set("却下を解除しました．取得は人の確認が必要です．" if is_read
                                  else "却下を解除しました．変更案は人の確認が必要です．")
            else:
                messagebox.showinfo("解除されていません", "却下の状態が変わったため，一覧を更新してください．", parent=dialog)

        ttk.Button(buttons, text="選択した却下を解除", command=restore).pack(side="right", padx=(0, 6))
        dialog.grab_set()

    def copy_attempt_reference():
        _, refs = selected_history()
        query = hist_filter.get().strip().casefold()
        reference = next((ref for ref in refs if ref.casefold() == query), refs[0] if refs else None)
        if reference:
            root.clipboard_clear()
            root.clipboard_append(reference)
            footer_status.set("依頼番号をコピーしました．")

    def show_attempt_details():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if row:
            evidence = attempt_evidence(store, attempt_id, row[6])
            reason = store.attempt_reason(attempt_id) if row[6] == "DECLINED" else None
            messagebox.showinfo(
                "依頼の詳細",
                f"状態　{attempt_state(row[6], row[9], row[5], reason)}（{row[6]}）\n依頼番号　{row[1] or '未設定'}\n"
                f"履歴ID　{row[0]}\n種類　{labelled(ATTEMPT_ACTIONS, row[5])}"
                f"{attempt_notes(store, attempt_id)}\n"
                f"{attempt_counts(row[7], row[8], detail=True)}"
                f"処理結果　{labelled(EFFECTS, row[9]) if row[9] else '結果不明'}"
                + (f"\n照合結果　{labelled(RESOLUTIONS, row[10])}" if row[10] else "")
                + ("\n\n送信は拒否されました．再送せず，履歴DBを確認してください．"
                   if row[6] == "HISTORY_PENDING" and row[9] == "none"
                   else f"\n\n{RECOVERY[row[6]]}" if row[6] in RECOVERY else "")
                + evidence,
                parent=root,
            )

    def open_selected_history_book(_event=None):
        sel = hist_table.selection()
        if not sel:
            return
        book = hist_table.item(sel[0], "values")[5]
        if not book:
            return
        notebook.select(perm_tab)
        book_filter.set("")
        refresh(select_book=book)

    def check_environment():
        try:
            rows = list(run_local_environment_checks(root))
        except Exception:
            env_status.set("環境: 確認失敗")
            env_status_label.configure(style="Warn.TLabel")
            if not env_status_label.winfo_manager():
                env_status_label.pack(side="right", padx=(0, 8))
            footer_status.set("動作環境を確認できませんでした．")
            messagebox.showerror(
                "動作環境の確認",
                "動作環境を確認できませんでした．\n作業フォルダと実行環境を確認して再試行してください．",
                parent=root,
            )
            return
        badge, report, all_ok = environment_check_summary(rows)
        env_status.set(badge)
        env_status_label.configure(style="Ok.TLabel" if all_ok else "Warn.TLabel")
        if not env_status_label.winfo_manager():
            env_status_label.pack(side="right", padx=(0, 8))
        if all_ok:
            footer_status.set("動作環境を確認しました．すべてOKです．")
        elif rows:
            failed = sum(1 for _, ok, _ in rows if not ok)
            footer_status.set(f"動作環境を確認しました．要対応が {failed}件あります．")
        else:
            footer_status.set("動作環境の確認項目を取得できませんでした．")
        messagebox.showinfo("動作環境の確認", report, parent=root)

    def toggle_pause():
        if not resolve_editor_draft("自動実行の一時停止・再開"):
            return
        try:
            pause = not store.paused()
        except sqlite3.Error:
            messagebox.showerror("読み込めません", "履歴と許可の保存先を確認してください．", parent=root)
            return
        action = "停止" if pause else "再開"
        if messagebox.askyesno(
            "自動実行の確認",
            f"自動実行を{action}しますか？\n人の確認が必要な依頼は引き続き確認画面に表示します．",
            parent=root, default="no",
        ):
            try:
                store.set_paused(pause)
            except sqlite3.Error:
                messagebox.showerror("保存できません", "設定値と履歴の保存先を確認してください．", parent=root)
                return
            refresh()

    book_table.bind("<<TreeviewSelect>>", on_book_select)
    book_filter.trace_add("write", lambda *_: render_book_list())
    add_button.configure(command=add_book)
    add_entry.bind("<Return>", add_book)
    fetch_meta_button.configure(command=lambda: fetch_metadata(state["selected_book"], force=True))

    hist_filter.trace_add("write", lambda *_: load_history_page(reset=True))
    hist_status_combo.bind("<<ComboboxSelected>>", lambda _e: load_history_page(reset=True))
    history_more.configure(command=load_history_page)
    hist_table.bind("<<TreeviewSelect>>", on_hist_select)
    attempt_details.configure(command=show_attempt_details)
    copy_reference.configure(command=copy_attempt_reference)
    copy_diagnostic.configure(command=copy_selected_diagnostic)
    copy_book_id.configure(command=copy_selected_book_id)
    open_sheet.configure(command=open_selected_sheet)
    review_again.configure(command=review_selected_proposal)
    compare_result.configure(command=compare_selected_proposal)
    restore_veto.configure(command=manage_vetoes)
    veto_from_files.configure(command=manage_vetoes)
    hist_table.bind("<Double-1>", open_selected_history_book)
    open_from_hist.configure(command=open_selected_history_book)

    env_check_button.configure(command=check_environment)
    pause_button.configure(command=toggle_pause)
    refresh_button.configure(command=refresh)
    root.bind("<F5>", lambda _e: refresh())

    def cleanup():
        if not resolve_editor_draft("管理画面の終了"):
            return
        root.destroy()

    close_button.configure(command=cleanup)
    root.protocol("WM_DELETE_WINDOW", cleanup)
    refresh()
    root.mainloop()
    return 0


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="spsheet-auto", description="依頼を受信し，許可を管理します．動作環境も確認できます．")
    parser.add_argument("command", choices=["manage", "start", "check", "check-receiver"],
                        help="manage で許可と履歴を管理し，start で受信を開始します．check で実行環境を，check-receiver で受信側との通信を確認します．")
    args = parser.parse_args(argv)
    if args.command == "start":
        from .server import start
        return start()
    if args.command == "check":
        from .diagnostics import main as check
        return check()

    from spsheet_core import receiver

    if args.command == "check-receiver":
        return receiver.check_receiver()
    if receiver.enabled():
        print("許可と履歴は受信側の端末で管理してください．", file=sys.stderr)
        return 1
    from spsheet_write.engine import Store as WriteStore
    return access.run(dashboard, store_class=WriteStore, manage=True)


if __name__ == "__main__":
    raise SystemExit(main())
