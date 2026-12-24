"""Tk confirmation for reading one spreadsheet with the person's own Google sign-in."""

KINDS = {"structure": "数式・設定", "header": "指定した行の値", "cells": "セルの値"}


def approve_sign_in(project, spreadsheet_id, *, kind, title="", reason=None, purpose=""):
    """Whether the person approves using their sign-in for this request."""
    import webbrowser
    from tkinter import ttk

    from spsheet_core import review_frame
    from spsheet_core import review_style as ui
    from spsheet_core.task_shell import TaskReviewShell

    shell = TaskReviewShell()
    root = shell.root
    root.title("Googleログインの使用  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 640, 480, min_width=520, min_height=400)
    outer = ttk.Frame(root, padding=(16, 10))
    outer.pack(fill="both", expand=True)
    layout = review_frame.build(
        outer,
        "自分のGoogleログインで読み取りますか？",
        [
            (f"案件　{project}", "CardStrong.TLabel"),
            (f"ファイル名　{title or '（承認するまで取得しません）'}", "Card.TLabel"),
            (f"対象ID　{spreadsheet_id}", "CardHint.TLabel"),
            (f"取得するもの　{KINDS[kind]}", "Card.TLabel"),
            *([(f"目的　{purpose}", "Card.TLabel")] if purpose else []),
        ],
        scroll=True,
    )
    if reason:
        review_frame.reason_block(layout.body, reason)[0].pack(fill="x", pady=(0, 6))
    note = ttk.Label(
        layout.body,
        text="サービスアカウントでは，このファイルを読み取れませんでした．"
        "承認すると，今回の依頼に限り，自分のGoogleアカウントの権限で読み取ります．"
        "AIに渡す内容は，次の確認画面か，設定済みの許可に従います．",
        wraplength=ui.px(layout.body, 560),
    )
    note.pack(anchor="w", pady=(0, 8))
    ui.wrap_to(note, layout.body, 16)
    ttk.Button(
        layout.body,
        text="ブラウザで開いて確かめる",
        command=lambda: webbrowser.open(f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"),
    ).pack(anchor="w")
    approved = False

    def close(accepted):
        nonlocal approved
        approved = accepted
        shell.mark_committed()
        root.destroy()

    review_frame.decisions(
        layout,
        on_decline=lambda: close(False),
        on_execute=lambda: close(True),
        execute_label="自分のログインで読み取る",
    )
    shell.bind_window(lambda: close(False))
    try:
        shell.wait()
        return approved
    finally:
        shell.destroy()
