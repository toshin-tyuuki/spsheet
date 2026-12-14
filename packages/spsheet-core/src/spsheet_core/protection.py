"""Local checks for accidental edits to the repository hooks."""
import os
from pathlib import Path
import subprocess

FILES = (
    "packages/spsheet-core/src/spsheet_core/guard.py",
    "packages/spsheet-core/src/spsheet_core/protection.py",
    ".codex/hooks.json",
    ".agents/hooks.json",
    ".claude/settings.json",
)
ROOT = Path(__file__).resolve().parents[4]


def developing():
    return os.environ.get("SPSHEET_GUARD_DEV") == "1"


def warning():
    if developing():
        return "開発用の環境です．通常利用には開発設定のない端末を開いてください．"
    root = ROOT
    try:
        result = subprocess.run(
            ["git", "diff", "--quiet", "--no-ext-diff", "HEAD", "--", *FILES],
            cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        if result.returncode == 1:
            return "実行前フックの本体または設定に未コミットの変更があります．変更内容を確認してください．"
        if result.returncode == 0 and subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", *FILES],
            cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        ).returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "実行前フックを確認できません．Gitとspsheetの作業フォルダを確認してください．"
