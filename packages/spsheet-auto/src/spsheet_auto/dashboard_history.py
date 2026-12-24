"""The "依頼の記録" tab of the management screen: history search, selection, undo and reconciliation."""

import sqlite3
import sys
import webbrowser
from pathlib import Path
from types import SimpleNamespace

from spsheet_core import access

from . import dashboard_data


def build_history_tab(root, hist_tab, store, *, footer_status, manage_vetoes, open_permissions):
    """Fill ``hist_tab`` and return what the rest of the screen needs from it."""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    from spsheet_core import review_style as ui
    from spsheet_core.review_style import ThreadWorker

    hist_bar = ttk.Frame(hist_tab)
    hist_bar.pack(fill="x", pady=(0, 6))
    hist_search_label = ttk.Label(hist_bar, text="検索", style="Hint.TLabel")
    hist_search_label.pack(side="left")
    hist_filter = tk.StringVar(root)
    hist_filter_entry = ttk.Entry(hist_bar, name="history_filter", textvariable=hist_filter, width=28)
    hist_filter_entry.pack(side="left", padx=(6, 10))
    search_tip = (
        "ファイル名・ID・状態・種類・番号の一部で部分一致検索します．\n"
        "完全な番号（依頼番号・履歴ID・提案参照）を入力すると完全一致で検索します．"
    )
    ui.tooltip(hist_search_label, search_tip)
    ui.tooltip(hist_filter_entry, search_tip)
    hist_status_row = ttk.Frame(hist_tab)
    hist_status_row.pack(fill="x", pady=(0, 6))
    ttk.Label(hist_status_row, text="結果", style="Hint.TLabel").pack(side="left")
    hist_status_filter = tk.StringVar(root, value="すべて")
    hist_status_group, hist_status_buttons = ui.segmented_choice(
        hist_status_row,
        hist_status_filter,
        tuple(dashboard_data.HISTORY_FILTERS),
        command=lambda: load_history_page(reset=True),
        name="hist_status_filter",
    )
    hist_status_group.pack(side="left", padx=(6, 0))
    ui.tooltip(hist_status_buttons["結果不明"], "送信中・結果不明・履歴未確定・共有の結果不明を表示します．")
    ui.tooltip(hist_status_buttons["見送り・禁止・停止"], "送信拒否・適用前の停止・見送り・却下を表示します．")
    hist_actions = ttk.Frame(hist_tab)
    hist_actions.pack(fill="x", pady=(0, 8))
    hist_refs = ttk.Frame(hist_actions)
    hist_refs.pack(fill="x")
    hist_recovery = ttk.Frame(hist_actions)
    hist_recovery.pack(fill="x", pady=(6, 0))
    history_more = ttk.Button(hist_bar, text="さらに読み込む")
    history_more.pack(side="right", padx=(6, 0))
    copy_diagnostic = ttk.Button(hist_bar, name="copy_diagnostic", text="診断情報をコピー")
    copy_diagnostic.pack(side="right", padx=(6, 0))
    ui.tooltip(
        copy_diagnostic,
        "spsheetの版，OS，結論，開発者向けの記録コードをコピーします．"
        "履歴と照合するための番号を含みます．シートID・本文・ローカルパスは含めません．",
    )
    attempt_details = ttk.Button(hist_refs, name="attempt_details", text="依頼の詳細", state="disabled")
    attempt_details.pack(side="left")
    open_from_hist = ttk.Button(
        hist_refs, name="open_history_book", text="選択したファイルの権限を開く", state="disabled"
    )
    open_from_hist.pack(side="left", padx=(6, 0))
    open_sheet = ttk.Button(hist_refs, name="open_history_sheet", text="シートを開く", state="disabled")
    open_sheet.pack(side="left", padx=(6, 0))
    ui.tooltip(open_sheet, "対象のシートをブラウザで開きます（独立型スクリプトでは使えません）．")
    copy_reference = ttk.Button(hist_refs, name="copy_reference_button", text="番号をコピー", state="disabled")
    copy_reference.pack(side="right")
    copy_book_id = ttk.Button(hist_refs, name="copy_history_book_id", text="IDをコピー", state="disabled")
    copy_book_id.pack(side="right", padx=(0, 6))
    ui.tooltip(copy_book_id, "スプレッドシートIDをコピーします．")
    ttk.Label(hist_recovery, text="復旧・照合", style="Hint.TLabel").pack(side="left", padx=(0, 8))
    review_again = ttk.Button(hist_recovery, name="review_again", text="変更案を人が再確認", state="disabled")
    review_again.pack(side="left")
    ui.tooltip(review_again, "未送信の変更案を確認画面で開き直します．適用済みや結果不明の行では使えません．")
    compare_result = ttk.Button(hist_recovery, text="現在値と提案を照合", state="disabled")
    compare_result.pack(side="left", padx=(6, 0))
    ui.tooltip(
        compare_result,
        "シートを変更せず，現在の値と元の提案を比較します．反映を確認できた場合だけ自動で記録します．\n"
        "未反映に見えても，Google側で処理中の要求がまだ反映されていないだけのことがあります．\n"
        "「適用されていなかった」と記録する前に，送信から十分な時間がたっているか確認してください．",
    )
    restore_veto = ttk.Button(hist_recovery, name="restore_veto", text="却下を解除", state="disabled")
    restore_veto.pack(side="left", padx=(6, 0))
    ui.tooltip(restore_veto, "選んだファイルの却下記録を確認・解除します．解除しても送信や出力は行いません．")
    undo_start = ttk.Button(hist_recovery, name="undo_start", text="変更を取り消す", state="disabled")
    undo_start.pack(side="left", padx=(6, 0))
    ui.tooltip(undo_start, "選択した適用を取り消す案を作成し，確認画面を表示します．自動では適用されません．")
    undo_delete = ttk.Button(hist_recovery, name="undo_delete", text="取り消し記録を削除", state="disabled")
    undo_delete.pack(side="left", padx=(6, 0))
    ui.tooltip(undo_delete, "選択した依頼の取り消し記録だけを削除します．シートの内容は変わりません．")

    hist_table = ui.treeview(
        hist_tab,
        (
            ("date", "日時", 150, False),
            ("status", "結果", 125, False),
            ("ops", "内容", 165, True),
            ("reference", "履歴ID・依頼番号", 185, True),
            ("name", "ファイル名", 155, True),
            ("id", "スプレッドシートID", 190, True),
        ),
        minwidth=80,
        name="history_table",
        wrap=True,
    )
    # IDs and reference numbers stay in the row (copy, details) but not in the default view.
    hist_table.configure(displaycolumns=("date", "status", "ops", "name"))
    hist_table.tag_configure("attention", foreground=ui.DANGER_FG, background=ui.DANGER_BG)

    state = {
        "comparing": False,
        "finding_proposal": False,
        "undoing": False,
        "history_context": None,
        "history_job": None,
        "history_generation": 0,
        "copy_ref_tip": dashboard_data.copy_reference_tooltip((), ""),
    }
    ui.tooltip(copy_reference, lambda: state["copy_ref_tip"])
    history_rows, row_actions = [], {}
    compare_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    history_worker = ThreadWorker(root, interval_ms=80, serialize=False)
    proposal_worker = ThreadWorker(root, interval_ms=80, serialize=False)

    def cancel_history_search():
        ui.cancel_after(root, state["history_job"])
        state["history_job"] = None

    def run_history_search():
        state["history_job"] = None
        load_history_page(reset=True)

    def schedule_history_search(*_args):
        sync_copy_reference_button()
        state["history_job"] = ui.schedule_debounced(
            root, state["history_job"], dashboard_data.HISTORY_SEARCH_DELAY_MS, run_history_search
        )

    def load_more_history():
        load_history_page(reset=state["history_job"] is not None)

    def render_history(rows, *, reset, context):
        titles, vetoed = context
        if reset:
            hist_table.delete(*hist_table.get_children())
            row_actions.clear()
        for row in rows:
            attempt_id, copy_refs, values, attention = dashboard_data.history_row_view(
                store, row, vetoed=vetoed, titles=titles
            )
            iid = hist_table.insert("", "end", values=values, tags=("attention",) if attention else ())
            row_actions[iid] = (attempt_id, copy_refs)
        on_hist_select()

    def update_history_titles(titles):
        for iid, title in dashboard_data.history_title_updates(history_rows, row_actions, titles):
            if hist_table.exists(iid):
                hist_table.set(iid, "name", title)

    def load_history_page(*, reset=False, titles=None):
        try:
            read_history_page(reset=reset, titles=titles)
        except sqlite3.Error:
            footer_status.set("依頼の記録を読み込めませんでした．保存先を確認してください．")

    def read_history_page(*, reset, titles):
        # Every request supersedes earlier ones; a worker result whose
        # generation no longer matches is stale and is discarded below.
        generation = state["history_generation"] + 1
        state["history_generation"] = generation
        if reset:
            cancel_history_search()
            context = dashboard_data.load_history_context(store, titles=titles)
        elif state["history_context"] is None:
            context = state["history_context"] = dashboard_data.load_history_context(store)
        else:
            context = state["history_context"]
        category = dashboard_data.HISTORY_FILTERS.get(hist_status_filter.get())
        query = hist_filter.get()
        cursor = None if reset or not history_rows else (history_rows[-1][4], history_rows[-1][0])
        if dashboard_data.partial_history_search(query):
            # A LIKE over every attempt cannot use an index, so it runs in the
            # worker; the indexed exact/empty paths stay synchronous.
            history_more.configure(state="disabled")

            def work():
                with store.reader() as reader:
                    return dashboard_data.history_page(reader, query, status_class=category, cursor=cursor)

            def done(result, error):
                if generation != state["history_generation"]:
                    return
                if error is not None:
                    footer_status.set("依頼の記録を検索できませんでした．保存先を確認してください．")
                    history_more.configure(state="normal" if history_rows else "disabled")
                    return
                rows, more = result
                if reset:
                    history_rows.clear()
                    state["history_context"] = context
                history_rows.extend(rows)
                history_more.configure(state="normal" if more else "disabled")
                render_history(rows, reset=reset, context=context)

            history_worker.submit(work, done)
            return
        rows, more = dashboard_data.history_page(store, query, status_class=category, cursor=cursor)
        if reset:
            history_rows.clear()
            state["history_context"] = context
        history_rows.extend(rows)
        history_more.configure(state="normal" if more else "disabled")
        render_history(rows, reset=reset, context=context)

    def selected_history():
        sel = hist_table.selection()
        return row_actions.get(sel[0], (None, ())) if sel else (None, ())

    def sync_copy_reference_button():
        _attempt_id, refs = selected_history()
        query = hist_filter.get()
        copy_reference.configure(text=dashboard_data.copy_reference_label(refs, query))
        state["copy_ref_tip"] = dashboard_data.copy_reference_tooltip(refs, query)

    def undo_record_exists(attempt_id):
        if not attempt_id:
            return False
        try:
            return store.has_undo_snapshot(attempt_id)
        except Exception:
            return False

    def is_undo_attempt(attempt_id):
        """True when this history row is an undo attempt for an earlier trial."""
        if not attempt_id:
            return False
        try:
            return store.undo_prior_for(attempt_id) is not None
        except Exception:
            return False

    def undo_available(attempt_id):
        """A live (unexpired, APPLIED, same-book) undo record for this row."""
        if not attempt_id:
            return False
        try:
            return store.undo_snapshot(attempt_id) is not None
        except Exception:
            return False

    def on_hist_select(_event=None):
        attempt_id, refs = selected_history()
        selected_row = next((row for row in history_rows if row[0] == attempt_id), None)
        buttons = {
            "open_from_hist": open_from_hist,
            "attempt_details": attempt_details,
            "copy_reference": copy_reference,
            "copy_book_id": copy_book_id,
            "open_sheet": open_sheet,
            "review_again": review_again,
            "compare_result": compare_result,
            "restore_veto": restore_veto,
        }
        states = dashboard_data.history_action_states(
            attempt_id,
            selected_row,
            has_refs=bool(refs),
            comparing=state["comparing"],
            undo=is_undo_attempt(attempt_id),
        )
        for name, enabled in states.items():
            buttons[name].configure(state="normal" if enabled else "disabled")
        undo_start.configure(state="normal" if undo_available(attempt_id) else "disabled")
        undo_delete.configure(state="normal" if undo_record_exists(attempt_id) else "disabled")
        sync_copy_reference_button()

    def copy_selected_book_id():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        if row and ui.copy_text(root, row[3]):
            footer_status.set("スプレッドシートIDをコピーしました．")

    def open_selected_sheet():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        if row and dashboard_data.is_spreadsheet(row[3]):
            webbrowser.open(f"https://docs.google.com/spreadsheets/d/{row[3]}/edit")

    def copy_selected_diagnostic():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        try:
            from importlib.metadata import version

            app_version = version("spsheet-auto")
        except Exception:
            app_version = "unknown"
        report = dashboard_data.diagnostic_text(
            row,
            version=app_version,
            platform_name=sys.platform,
            stage=row and store.attempt_stage(attempt_id),
            reason=row and store.attempt_reason(attempt_id),
        )
        if ui.copy_text(root, report):
            footer_status.set("シート内容やファイルパスを含まない診断情報をコピーしました．")

    def start_undo_selected():
        if state["undoing"] or state["finding_proposal"] or state["comparing"]:
            return
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row or not undo_available(attempt_id):
            return
        if not messagebox.askyesno(
            "変更を取り消す",
            "選択した適用を取り消す案を作成し，確認画面を表示しますか？\n"
            "取り消しは通常の確認画面を通ります．自動では適用されません．",
            parent=root,
            default="no",
        ):
            return
        # The undo review opens its own Tk root; hide this one meanwhile.
        state["undoing"] = True
        root.withdraw()
        try:
            from spsheet_write.cli import execute_undo_local

            result = execute_undo_local(attempt_id=attempt_id, project=None, report=lambda message, **_kwargs: None)
        except Exception as exc:
            result = exc
        finally:
            root.deiconify()
            state["undoing"] = False
        if isinstance(result, Exception):
            messagebox.showerror(
                "取り消しを開始できません",
                f"取り消し案を作成できませんでした（{type(result).__name__}）．",
                parent=root,
            )
            on_hist_select()
            return
        footer_status.set(
            "取り消しの確認が終わりました．結果は「依頼の記録」で確認してください．"
            if getattr(result, "code", 1) == 0
            else "取り消しを適用できませんでした．結果は「依頼の記録」で確認してください．"
        )
        load_history_page(reset=True)

    def delete_undo_selected():
        attempt_id, _ = selected_history()
        if not attempt_id or not undo_record_exists(attempt_id):
            return
        warning = (
            "\n\nこの変更の取り消しは結果が確定していません．"
            "削除すると現在値と照合できなくなり，シートを人が確かめて結果を記録することになります．"
            if store.undo_unresolved(attempt_id)
            else ""
        )
        if not messagebox.askyesno(
            "取り消し記録を削除",
            "選択した依頼の取り消し記録を削除しますか？\n"
            "削除後はこの変更を取り消せなくなります．シートの内容は変わりません．" + warning,
            parent=root,
            default="no",
        ):
            return
        try:
            with access.exclusive(access.home()):
                deleted = store.delete_undo_snapshot(attempt_id)
        except access.Busy:
            messagebox.showerror("削除できません", "別の依頼を処理中です．終了後に再度お試しください．", parent=root)
            return
        except OSError, sqlite3.Error, ValueError:
            messagebox.showerror("削除できません", "実行ロックと履歴DBを確認してください．", parent=root)
            return
        footer_status.set("取り消し記録を削除しました．" if deleted else "取り消し記録がありませんでした．")
        on_hist_select()

    def review_selected_proposal():
        if state["undoing"] or state["finding_proposal"] or state["comparing"]:
            return
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row or is_undo_attempt(attempt_id):
            return
        # A veto-filtered subset trial records the subset fingerprint; the
        # file and the retry guard both identify the original proposal.
        file_ref = dashboard_data.file_proposal_ref(store, attempt_id, row[2])

        def located(path, error):
            state["finding_proposal"] = False
            if error is not None:
                path = None
            path = path or filedialog.askopenfilename(
                parent=root,
                title="人が再確認する変更案を選択",
                filetypes=[("JSON", "*.json"), ("すべてのファイル", "*.*")],
            )
            if not path:
                on_hist_select()
                return
            # The retry opens its own Tk root and loop; hide this one so it cannot be re-entered or closed meanwhile.
            root.withdraw()
            try:
                from spsheet_write.cli import main as write_main

                if not row[2]:
                    raise ValueError("元の変更案を特定できません．")
                result = write_main(["retry", str(path)], expected_ref=file_ref)
            except SystemExit as exc:  # argparse refuses an unreadable or invalid file this way.
                result = exc.code if type(exc.code) is int else 1
            except Exception as exc:
                result = exc
            finally:
                root.deiconify()
            if isinstance(result, Exception):
                on_hist_select()
                messagebox.showerror(
                    "再確認できません", f"変更案を再確認できませんでした．\n{type(result).__name__}", parent=root
                )
                return
            footer_status.set(
                "変更案の再確認が終わりました．結果は「依頼の記録」で確認してください．"
                if result == 0
                else "変更の適用や候補の出力を確認できません．再送せず「依頼の記録」で結果を確認してください．"
            )
            load_history_page(reset=True)

        # Reading and fingerprinting a large proposal stays off the UI thread.
        location = store.attempt_proposal(attempt_id)
        state["finding_proposal"] = True
        review_again.configure(state="disabled")
        footer_status.set("変更案を探しています…")
        proposal_worker.submit(lambda: dashboard_data.find_proposal(row[2], location, original_ref=file_ref), located)

    def compare_selected_proposal():
        if state["comparing"] or state["finding_proposal"]:
            return
        attempt_id, _ = selected_history()
        if not attempt_id:
            return
        attempt = store.attempt(attempt_id)

        def manual_record(current, prompt, *, expected=None):
            """The existing manual settlement dialog: ask, then record once."""
            answer = messagebox.askyesnocancel("照合結果を記録", prompt, parent=root, default="cancel")
            if answer is None:
                return False
            if expected is not None and answer != expected:
                messagebox.showerror("記録できません", "記録済みの結果と一致しないため，記録しません．", parent=root)
                return False
            try:
                recorded = dashboard_data.record_resolution(store, attempt_id, current, applied=answer)
            except access.Busy:
                messagebox.showerror(
                    "記録できません", "別の依頼を処理中です．終了後に再度照合してください．", parent=root
                )
                return False
            except OSError, ValueError, sqlite3.Error:
                messagebox.showerror("記録できません", "実行ロックと履歴の保存先を確認してください．", parent=root)
                return False
            if not recorded:
                messagebox.showerror(
                    "記録できません", "状態が変わりました．履歴を読み込み直してください．", parent=root
                )
            load_history_page(reset=True)
            return recorded

        def record_by_hand(current):
            manual_record(
                current,
                "スプレッドシートの変更履歴で確かめた結果を記録します．送信や再送はしません．\n"
                "「いいえ」の前に，送信から十分な時間がたっているか確認してください．\n\n"
                "はい　　　：適用されていた\nいいえ　　：適用されていなかった（人が再確認できるようになります）\n"
                "キャンセル：記録しない",
            )

        def begin_compare(plan, selected):
            try:
                pre_values = store.pre_send_values(attempt_id)
            except Exception as exc:
                on_hist_select()
                messagebox.showerror(
                    "照合できません", f"変更案を照合できませんでした（{type(exc).__name__}）．", parent=root
                )
                return
            state["comparing"] = True
            compare_result.configure(state="disabled")
            footer_status.set("現在値と提案を照合しています…")

            def finish_comparison(result, error):
                state["comparing"] = False
                try:
                    if error is not None:
                        footer_status.set("変更案を照合できませんでした．")
                        messagebox.showerror(
                            "照合できません", f"変更案を照合できませんでした（{type(error).__name__}）．", parent=root
                        )
                        return
                    messagebox.showinfo("現在値と提案値の照合", dashboard_data.comparison_report(result), parent=root)
                    footer_status.set("現在値と提案の照合が終わりました．")
                    row = store.attempt(attempt_id)
                    if not row or row[6] not in ("UNKNOWN", "DISPATCHING"):
                        return
                    verdict = dashboard_data.resolution_verdict(result)
                    if verdict is not None:
                        # Applied-only: a verified read-back through the same
                        # exclusive, atomic path as a person's verified answer.
                        # "Not applied" never reaches here; the person decides
                        # below after checking enough time has passed.
                        try:
                            recorded = dashboard_data.record_resolution(store, attempt_id, row[6], applied=verdict)
                        except access.Busy:
                            messagebox.showerror(
                                "記録できません", "別の依頼を処理中です．終了後に再度照合してください．", parent=root
                            )
                            return
                        except OSError, ValueError, sqlite3.Error:
                            messagebox.showerror(
                                "記録できません", "実行ロックと履歴の保存先を確認してください．", parent=root
                            )
                            return
                        if not recorded:
                            messagebox.showerror(
                                "記録できません", "状態が変わりました．履歴を読み込み直してください．", parent=root
                            )
                        else:
                            footer_status.set("照合結果を記録しました．反映されていたことを確認しました．")
                        load_history_page(reset=True)
                        return
                    record_by_hand(row[6])
                finally:
                    on_hist_select()

            def work():
                from spsheet_core import google

                return dashboard_data.compare_prepared_write(
                    plan, selected, lambda: google.reader().http_client, pre_values=pre_values
                )

            compare_worker.submit(work, finish_comparison)

        def located(path, error):
            state["finding_proposal"] = False
            if error is not None:
                path = None
            path = path or filedialog.askopenfilename(
                parent=root,
                title="照合する元の変更案を選択",
                filetypes=[("JSON", "*.json"), ("すべてのファイル", "*.*")],
            )
            if not path:
                on_hist_select()
                return
            try:
                from spsheet_write.changes import load_plan

                plan = load_plan(Path(path))
                selected = dashboard_data.prepare_unresolved_write(store, attempt_id, plan)
            except Exception as exc:
                on_hist_select()
                messagebox.showerror(
                    "照合できません", f"変更案を照合できませんでした（{type(exc).__name__}）．", parent=root
                )
                return
            begin_compare(plan, selected)

        def located_undo(prepared, error):
            state["finding_proposal"] = False
            if error is not None:
                on_hist_select()
                # prepare_unresolved_undo raises only fixed, value-free reasons.
                reason = (
                    str(error)
                    if isinstance(error, ValueError)
                    else (f"変更案を照合できませんでした（{type(error).__name__}）．")
                )
                messagebox.showerror("照合できません", reason, parent=root)
                row = store.attempt(attempt_id)
                if isinstance(error, dashboard_data.UndoRecordMissing) and row:
                    record_by_hand(row[6])
                    on_hist_select()
                return
            plan, selected = prepared
            begin_compare(plan, selected)

        pending_result = dashboard_data.history_pending_result(store, attempt_id)
        if pending_result is not None:
            # The known effect is already recorded and the pre-send values
            # are gone, so there is no sheet comparison to run. Show the
            # recorded result and settle it only through the same manual
            # dialog as an unknown result; never record automatically.
            messagebox.showinfo("履歴未確定の記録", dashboard_data.history_pending_report(pending_result), parent=root)
            manual_record(
                "HISTORY_PENDING",
                "記録済みの結果を履歴に確定します．送信や再送はしません．\n\n"
                "はい　　　：適用されていた\nいいえ　　：適用されていなかった（人が再確認できるようになります）\n"
                "キャンセル：記録しない",
                expected=pending_result,
            )
            on_hist_select()
            return

        if is_undo_attempt(attempt_id):
            # An undo proposal was never a file: rebuild it from the prior
            # trial's saved record instead of asking for a proposal file.
            # Rebuilding and verifying stay off the UI thread.
            state["finding_proposal"] = True
            compare_result.configure(state="disabled")
            footer_status.set("取り消しの記録から変更案を作成しています…")

            def rebuild():
                with store.reader() as reader:
                    return dashboard_data.prepare_unresolved_undo(reader, attempt_id)

            proposal_worker.submit(rebuild, located_undo)
            return

        # Reading and fingerprinting a large proposal stays off the UI thread.
        location = store.attempt_proposal(attempt_id)
        file_ref = dashboard_data.file_proposal_ref(store, attempt_id, attempt[2] if attempt else None)
        state["finding_proposal"] = True
        compare_result.configure(state="disabled")
        footer_status.set("変更案を探しています…")
        proposal_worker.submit(
            lambda: dashboard_data.find_proposal(attempt[2] if attempt else None, location, original_ref=file_ref),
            located,
        )

    def copy_attempt_reference():
        _, refs = selected_history()
        reference = dashboard_data.select_copy_reference(refs, hist_filter.get())
        if reference and ui.copy_text(root, reference):
            kind = dashboard_data.reference_kind(reference) or "番号"
            footer_status.set(f"{kind}をコピーしました．")

    def show_attempt_details():
        attempt_id, _ = selected_history()
        row = store.attempt(attempt_id) if attempt_id else None
        if not row:
            return
        summary_text, developer_text = dashboard_data.attempt_detail_sections(store, row)
        conclusion_text, _, rest_summary = summary_text.partition("\n\n")
        request_ref = row[1] or ""
        dialog = ui.modal_dialog(root, name="attempt_detail_dialog", title="依頼の詳細")
        ui.fit_window(dialog, 580, 360, min_width=460, min_height=260)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill="both", expand=True)
        footer_bar = ttk.Frame(body)
        footer_bar.pack(side="bottom", fill="x", pady=(10, 0))
        ui.divider(body, side="bottom", pady=(10, 0))
        conclusion_label = ttk.Label(
            body,
            name="detail_conclusion_text",
            text=conclusion_text,
            justify="left",
            wraplength=ui.px(body, 540),
        )
        conclusion_label.pack(anchor="w", fill="x")
        ui.wrap_to(conclusion_label, body, 36)
        if request_ref:
            req_row = ttk.Frame(body, name="detail_request_row")
            req_row.pack(fill="x", pady=(6, 0))
            ttk.Label(
                req_row,
                text=f"依頼番号　{dashboard_data.short_request_ref(request_ref)}",
                style="Hint.TLabel",
            ).pack(side="left")
            req_copied = tk.StringVar(dialog, value="")

            def copy_request_ref():
                if ui.copy_text(root, request_ref):
                    req_copied.set("コピーしました．")
                    footer_status.set("依頼番号をコピーしました．")

            copy_req_btn = ttk.Button(
                req_row,
                name="detail_copy_request",
                text="依頼番号をコピー",
                style="Compact.TButton",
                command=copy_request_ref,
            )
            copy_req_btn.pack(side="left", padx=(8, 0))
            ui.tooltip(copy_req_btn, f"完全な依頼番号（{request_ref}）をコピーします．")
            ttk.Label(req_row, textvariable=req_copied, style="Hint.TLabel").pack(side="left", padx=(8, 0))
        summary_label = ttk.Label(
            body,
            name="detail_summary_text",
            text=rest_summary,
            justify="left",
            wraplength=ui.px(body, 540),
        )
        if rest_summary:
            summary_label.pack(anchor="w", fill="x", pady=(8, 0))
            ui.wrap_to(summary_label, body, 36)

        toggle_row = ttk.Frame(body)
        toggle_row.pack(fill="x", pady=(12, 4))
        dev_frame = ttk.Frame(body, name="detail_developer_frame")
        dev_text = ui.text_box(
            dev_frame,
            name="detail_developer_text",
            readonly=True,
            mono=True,
            height=9,
            wrap="word",
            scroll="y",
            padx=8,
            pady=6,
        )
        dev_text.insert("1.0", developer_text)
        dev_text.configure(state="disabled")
        dev_text.pack(side="left", fill="both", expand=True)

        expanded = {"open": False, "collapsed_height": 360}

        def copy_developer():
            if ui.copy_text(root, developer_text):
                footer_status.set("開発者向けの詳細をコピーしました．")

        copy_dev_button = ttk.Button(toggle_row, text="詳細をコピー", command=copy_developer)

        def toggle_developer():
            expanded["open"] = not expanded["open"]
            if expanded["open"]:
                expanded["collapsed_height"] = max(dialog.winfo_height(), ui.px(dialog, 360))
                toggle_button.configure(text="開発者向けの詳細を隠す")
                copy_dev_button.pack(side="right")
                dev_frame.pack(fill="both", expand=True, pady=(4, 0))
                ui.fit_window(
                    dialog,
                    max(dialog.winfo_width(), ui.px(dialog, 580)),
                    max(dialog.winfo_height(), ui.px(dialog, 480)),
                    measured=True,
                )
            else:
                toggle_button.configure(text="開発者向けの詳細を表示")
                copy_dev_button.pack_forget()
                dev_frame.pack_forget()
                ui.fit_window(
                    dialog,
                    max(dialog.winfo_width(), ui.px(dialog, 580)),
                    expanded["collapsed_height"],
                    measured=True,
                )

        toggle_button = ttk.Button(
            toggle_row,
            name="detail_toggle",
            text="開発者向けの詳細を表示",
            command=toggle_developer,
        )
        toggle_button.pack(side="left")
        ui.tooltip(toggle_button, "内部コード，依頼番号，履歴ID，提案参照，共有記録のハッシュを表示します．")

        close_btn = ttk.Button(footer_bar, name="detail_close", text="閉じる", command=dialog.destroy)
        close_btn.pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        ui.activate_modal(dialog, on_escape=lambda _e: dialog.destroy(), guard_modal_child=True, focus=close_btn)
        dialog.wait_window()

    def open_selected_history_book(_event=None):
        sel = hist_table.selection()
        if not sel:
            return
        book = hist_table.item(sel[0], "values")[5]
        if not book:
            return
        open_permissions(book)

    hist_filter.trace_add("write", schedule_history_search)
    history_more.configure(command=load_more_history)
    hist_table.bind("<<TreeviewSelect>>", on_hist_select)
    attempt_details.configure(command=show_attempt_details)
    copy_reference.configure(command=copy_attempt_reference)
    copy_diagnostic.configure(command=copy_selected_diagnostic)
    copy_book_id.configure(command=copy_selected_book_id)
    open_sheet.configure(command=open_selected_sheet)
    review_again.configure(command=review_selected_proposal)
    undo_start.configure(command=start_undo_selected)
    undo_delete.configure(command=delete_undo_selected)
    compare_result.configure(command=compare_selected_proposal)
    restore_veto.configure(command=manage_vetoes)
    hist_table.bind("<Double-1>", open_selected_history_book)
    open_from_hist.configure(command=open_selected_history_book)

    def update_titles(titles):
        if state["history_context"] is not None:
            _, vetoed = state["history_context"]
            state["history_context"] = (titles, vetoed)
        update_history_titles(titles)

    def selected_book():
        attempt_id, _ = selected_history()
        row = next((row for row in history_rows if row[0] == attempt_id), None)
        return row[3] if row else None

    return SimpleNamespace(
        load=load_history_page,
        cancel_search=cancel_history_search,
        update_titles=update_titles,
        selected_book=selected_book,
    )
