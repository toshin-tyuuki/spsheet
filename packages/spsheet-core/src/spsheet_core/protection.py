"""What the pre-tool hook protects, and the check for accidental edits to the hook itself.

The patterns run on text that guard.normalize has lower-cased, with / as the separator.
"""

import os
import re
import subprocess
from pathlib import Path

FILES = (
    "packages/spsheet-core/src/spsheet_core/guard_syntax.py",
    "packages/spsheet-core/src/spsheet_core/guard_parser.ps1",
    "packages/spsheet-core/src/spsheet_core/guard.py",
    "packages/spsheet-core/src/spsheet_core/protection.py",
    ".codex/hooks.json",
    ".agents/hooks.json",
    ".claude/settings.json",
    ".muse/hooks.json",
    ".opencode/plugins/spsheet.js",
)
ROOT = Path(__file__).resolve().parents[4]
# Only a human sets this, in the terminal that starts a development session.
GUARD_VARIABLE = "spsheet_guard_dev"
# Only a human sets these: where requests go, which key writes, and who may read shared GAS.
KEY_VARIABLES = ("spsheet_receiver", "spsheet_write_key", "spsheet_gas_reader")

_EDGE = r"(?<![\w.-])"
_END = r"(?![\w.-])"
# Service account keys and gspread's key folders. Never readable, in either mode.
# The suffix must not span whitespace: "token file.json" is not matched by name
# alone, while a real token under the private APP_STATE folders still is.
CREDENTIALS = re.compile(
    r"(?:^|[/\s=:])(?:service_account|credentials|authorized_user|token|client_secret)[^/\s]*\.json"
    + _END
    + r"|(?:^|[/\s=:])\.clasprc\.json"
    + _END
    + r"|(?:appdata/roaming|\.config)/gspread"
    + _END
)
# Key files by extension: in shell text these read like attribute access, so paths only.
KEY_FILE = re.compile(r"\.(?:pem|key|p12|pfx)$")
# Permissions, approvals, history and personal saves (~/.spsheet-auto), and the receiver's session key.
APP_STATE = re.compile(_EDGE + r"\.spsheet-(?:auto|receiver)(?![\w-])")
# Inventory results list many files at once; keep them out of AI disclosure.
# Only the script's generated names count: bare inventory.json and the
# timestamp form it generates (%Y%m%dT%H%M%S%fZ), with rerun counters.
# The counters may repeat (…Z-2-3): the old fresh-path loop appended each
# new counter to the already-suffixed stem, so those files exist too.
# A date-only name (inventory-20261219.json) is never generated, so it is
# not a result by name alone.
# inventory-data.json and other inventory-*.json names stay readable by name;
# results saved under the private default folder are denied by APP_STATE.
INVENTORY_OUTPUT = re.compile(_EDGE + r"inventory(?:-\d{8}t\d{6}(?:\d+)?z(?:-\d+)*)?\.json" + _END)
# Legacy cell exports carry no record of a human releasing them. Project names may contain spaces.
REVIEWED = re.compile(_EDGE + r"(?:projects/[^/\n]+/reviewed(?:/|\s|$)|output/reviewed-cells[^/\n]*\.json)")
# Released cell values and Apps Script sources: readable, but only the release step writes them.
SHARED = re.compile(_EDGE + r"projects/[^/\n]+/(?:shared|sources)(?:/|\s|$)")
SOURCE = re.compile(_EDGE + r"packages/[^/\s]+/src(?:/|\s|$)")
HOOK = re.compile(_EDGE + r"(?:" + "|".join(re.escape(path) for path in FILES) + r"|guard\.py|protection\.py)" + _END)
# Agent settings can switch hooks off or start a session in development mode.
AGENT_SETTINGS = re.compile(
    _EDGE + r"(?:\.claude/settings(?:\.local)?\.json|\.codex/(?:config\.toml|hooks\.json)"
    r"|\.agents/hooks\.json|\.gemini/settings\.json|\.muse/hooks\.json|\.config/muse/settings\.json"
    r"|\.opencode/plugins?(?:/\S*)?|opencode\.jsonc?)" + _END
)


def developing():
    return os.environ.get("SPSHEET_GUARD_DEV") == "1"


def warning():
    if developing():
        return "開発用の環境です．通常利用には開発設定のない端末を開いてください．"
    root = ROOT
    try:
        result = subprocess.run(
            ["git", "diff", "--quiet", "--no-ext-diff", "HEAD", "--", *FILES],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if result.returncode == 1:
            return "実行前フックの本体または設定に未コミットの変更があります．変更内容を確認してください．"
        if (
            result.returncode == 0
            and subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", *FILES],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).returncode
            == 0
        ):
            return None
    except OSError, subprocess.TimeoutExpired:
        pass
    return "実行前フックを確認できません．Gitとspsheetの作業フォルダを確認してください．"
