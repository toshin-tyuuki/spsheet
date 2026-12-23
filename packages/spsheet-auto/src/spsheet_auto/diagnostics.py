"""Human-run checks for the local spsheet environment."""

import importlib.util
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from spsheet_core import access, projects, protection

ROOT = protection.ROOT
MIGRATION_GUIDE = "docs/developer/integration-db.md"
MIGRATION_COMMAND = "uv run --locked --no-sync python scripts/migrate_history.py"
BOUNDARY_NOTICE = (
    "鍵，ユーザー設定，許可・試行の中身，実シートへの接続は検査していません"
    "（履歴DBは版と未解決件数のみ読み取り専用で確認）．"
)
_UNSET = object()
UNCHECKED = object()  # hook_issue before any check has run: neither OK nor a problem (ok is None).


def _unresolved_count(db):
    """Count unresolved attempts using the same state set as the history filter."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
        return None
    columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)")}
    if "state" not in columns:
        return None
    states = access.ATTEMPT_HISTORY["unresolved"]
    placeholders = ",".join("?" for _ in states)
    return db.execute(f"SELECT COUNT(*) FROM attempts WHERE state IN ({placeholders})", states).fetchone()[0]


def check_history_db(home_dir=None):
    """Inspect only history DB schema version and unresolved count in read-only mode."""
    folder = access.home() if home_dir is None else Path(home_dir)
    path = access.runtime_database(folder)
    try:
        projects.direct(folder)
        projects.direct(path)
        if not path.exists():
            return ("履歴DB（未作成）", True, "")
        if not path.is_file():
            return ("履歴DB（形式を確認できません）", False, "保存先が通常のファイルか確認してください．")
        if path.stat().st_nlink != 1:
            return ("履歴DB（保存先エラー）", False, "保存先にハードリンクは使えません．")
    except OSError, ValueError:
        return ("履歴DB（保存先を確認できません）", False, "保存先のリンク状態と権限を確認してください．")

    uri = path.absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            (version,) = db.execute("PRAGMA user_version").fetchone()
            if version == 0 and not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                return ("履歴DB（空・初回起動時に初期化）", True, "")
            unresolved = _unresolved_count(db)
            count_note = f"・未解決 {unresolved}件" if unresolved is not None else ""
            if version > access.HISTORY_VERSION:
                return (
                    f"履歴DB（版 {version}{count_note}・未対応の新しい版）",
                    False,
                    f"このspsheetより新しい形式の履歴DBです．DBを変更せず，spsheetを更新してください（{MIGRATION_GUIDE}）．",
                )
            migration_guidance = (
                "管理画面・受信プロセス・実行中のコマンドをすべて停止し，history.sqlite と副ファイル（-wal 等）を保全してから，"
                f"対話端末で次を実行してください（手順：{MIGRATION_GUIDE}）：\n{MIGRATION_COMMAND}"
            )
            if version != access.HISTORY_VERSION:
                return (f"履歴DB（版 {version}{count_note}・移行が必要）", False, migration_guidance)
            try:
                access.reject_legacy_history(db)
            except access.UnsupportedHistory:
                return (f"履歴DB（版 {version}{count_note}・旧形式・移行が必要）", False, migration_guidance)
            return (f"履歴DB（版 {version}{count_note}）", True, "")
    except OSError, sqlite3.Error:
        return (
            "履歴DB（読み取り失敗）",
            False,
            f"履歴DBの状態とアクセス権を確認してください．DBを削除せず，{MIGRATION_GUIDE} を確認してください．",
        )


def runtime_modes(env=None, *, hook_issue=_UNSET, developing=None):
    """Describe this terminal's configured execution mode without reading keys or connecting."""
    environ = os.environ if env is None else env
    receiver_set = "SPSHEET_RECEIVER" in environ
    receiver_valid = environ.get("SPSHEET_RECEIVER") == "1"
    gas_reader_set = "SPSHEET_GAS_READER" in environ
    gas_reader_valid = bool(environ.get("SPSHEET_GAS_READER", "").strip())

    if not receiver_set:
        receiver = (
            "直接実行",
            True,
            "この端末で依頼を直接処理します（SPSHEET_RECEIVER 未設定）．",
        )
    elif receiver_valid:
        receiver = (
            "受信プロセス経由",
            True,
            "この端末から受信プロセスへ転送します．到達性は spsheet-auto check-receiver で確認します．",
        )
    else:
        receiver = (
            "受信プロセス経由（設定異常）",
            False,
            "SPSHEET_RECEIVER が 1 以外です．直接実行には戻りません．1 を設定するか解除してください．",
        )

    if not gas_reader_set:
        separation = (
            "未設定",
            True,
            "別OSユーザーへのGAS読み取り権限付与は無効です（分離モードの受信側では SPSHEET_GAS_READER を設定）．",
        )
    elif gas_reader_valid:
        separation = (
            "設定あり",
            True,
            "これから共有するGASに別OSユーザーへの読み取り権限を付けます．OS権限の実動作は別途確認してください．",
        )
    else:
        separation = (
            "設定異常（空文字）",
            False,
            "SPSHEET_GAS_READER が空文字のためGASの共有が止まります．名前を設定するか解除してください．",
        )

    if hook_issue is _UNSET:
        is_dev = (
            (environ.get("SPSHEET_GUARD_DEV") == "1")
            if (developing is None and env is not None)
            else (protection.developing() if developing is None else bool(developing))
        )
        issue = "開発用の環境です．" if is_dev else protection.warning()
    else:
        issue = hook_issue
        if developing is not None:
            is_dev = bool(developing)
        else:
            is_dev = isinstance(issue, str) and "開発用" in issue

    if is_dev:
        hook = (
            "開発用モード",
            False,
            "開発用の環境（SPSHEET_GUARD_DEV=1）です．通常利用には開発設定のない端末を開いてください．",
        )
    elif issue is UNCHECKED:
        hook = ("未確認", None, "まだ確認していません．「動作環境を確認」で確認します．")
    elif issue is None:
        hook = (
            "保護対象は一致",
            True,
            "実行前フックの本体・設定に未コミットの変更はありません（ハーネス上での有効性は別途確認）．",
        )
    else:
        hook = (
            "要確認",
            False,
            "フックの保護対象に未コミットの変更がないか確認してください（docs/user/agent-installation.md）．",
        )

    return {"receiver": receiver, "separation": separation, "hook": hook}


def runtime_mode_badge(env=None, *, hook_issue=_UNSET, developing=None):
    """Compact header badge, tooltip text, and OK flag (None: not yet checked) for the management UI."""
    modes = runtime_modes(env=env, hook_issue=hook_issue, developing=developing)
    receiver_label, receiver_ok, receiver_detail = modes["receiver"]
    sep_label, sep_ok, sep_detail = modes["separation"]
    hook_label, hook_ok, hook_detail = modes["hook"]
    parts = [receiver_label]
    if sep_label != "未設定":
        parts.append(f"分離：{sep_label}")
    if hook_ok is not True:
        parts.append(f"フック：{hook_label}")
    badge = "構成：" + "・".join(parts)
    tip = (
        "この端末の動作モードです（受信側の到達性やOS権限は別途確認）．\n"
        f"受信プロセス：{receiver_label}（{receiver_detail}）\n"
        f"分離モード：{sep_label}（{sep_detail}）\n"
        f"実行前フック：{hook_label}（{hook_detail}）\n"
        "詳細：docs/user/auto.md，docs/user/agent-installation.md"
    )
    oks = (receiver_ok, sep_ok, hook_ok)
    return badge, tip, False if False in oks else None if None in oks else True


def checks(*, root=ROOT, python_version=None, find_spec=None, tk=None, gui_ok=None, home=None, env=None):
    """Return local setup checks without reading keys, user settings, or row contents.

    A caller that already shows a window passes ``gui_ok=True``; Tk is then not
    touched, so the checks can run off the screen thread.
    """
    python_version = python_version or sys.version_info
    find_spec = find_spec or importlib.util.find_spec
    rows = [
        ("作業フォルダ", Path.cwd().resolve() == root.resolve(), "リポジトリのルートでコマンドを実行してください．"),
        ("Python 3.14 以降", python_version >= (3, 14), "uv sync --locked を実行してから uv run を使ってください．"),
        ("spsheet共通パッケージ", find_spec("spsheet_core") is not None, "uv sync --locked を実行してください．"),
        ("Google Sheets接続ライブラリ", find_spec("gspread") is not None, "uv sync --locked を実行してください．"),
    ]
    gui_hint = "Tkが利用でき，ウィンドウを表示できる環境で再実行してください．"
    if gui_ok is None:
        try:
            if tk is None:
                import tkinter as tk
            window = tk.Tk()
            try:
                window.withdraw()
                window.update_idletasks()
            finally:
                try:
                    window.destroy()
                except Exception:
                    pass
            gui_ok = True
        except ImportError:
            gui_ok = False
            gui_hint = "使用中のPythonでtkinterとTkを読み込めるか確認してください．"
        except Exception as exc:
            gui_ok = False
            if "font" in str(exc).lower():
                gui_hint = "Tkでフォントを読み込めません．フォントとfontconfigの設定を確認してください．"
    rows.append(("確認画面", gui_ok, gui_hint))

    issue = protection.warning()
    modes = runtime_modes(env=env, hook_issue=issue)
    receiver_label, receiver_ok, receiver_detail = modes["receiver"]
    sep_label, sep_ok, sep_detail = modes["separation"]
    _hook_label, hook_ok, hook_detail = modes["hook"]
    rows.append(("実行前フックの保護対象", hook_ok, hook_detail))
    rows.append((f"実行モード（この端末）：{receiver_label}", receiver_ok, receiver_detail))
    rows.append((f"分離モード（GAS共有権限）：{sep_label}", sep_ok, sep_detail))
    rows.append(check_history_db(home))
    return rows


def main():
    rows = checks()
    for label, ok, guidance in rows:
        print(f"{'OK' if ok else '要対応'}　{label}")
        if not ok and guidance:
            print(f"  {guidance}")
    print(BOUNDARY_NOTICE)
    return 0 if all(ok for _, ok, _ in rows) else 1
