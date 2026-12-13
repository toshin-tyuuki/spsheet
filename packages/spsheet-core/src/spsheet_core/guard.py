"""PreToolUse checks shared by Codex, Claude Code and Antigravity.

Never print tool inputs or file contents.
"""
import json
import os
from pathlib import Path
import re
import sys

from . import protection

STOP = (
    "この操作とそれに依存する作業を直ちに停止してください．"
    "再試行，別の手段での実行，制限の変更は禁止です．"
    "拒否された操作と理由をユーザーに伝え，人の対応を待ってください．"
)
HUMAN = "この操作は人だけが実行できます．" + STOP
UNDETERMINED = "spsheet が操作を判定できなかったため，実行を拒否しました．" + STOP
PROTECTED = "実行前フックの本体と設定は通常利用中に変更できません．" + STOP
EDIT = {"write", "edit", "multiedit", "notebookedit", "write_file", "edit_file", "apply_patch"}
HOOK_PATH = re.compile(
    r"(?<![\w.-])(?:" + "|".join(re.escape(path) for path in protection.FILES)
    + r"|guard\.py|protection\.py)(?![\w.-])"
)
SHELL = {"bash", "powershell", "run_command", "exec_command"}
COMMAND = re.compile(
    r"(?<![\w-])spsheet-auto(?:\.exe)?(?=\s|$|[;&|])"
    r"|(?<![\w-])spsheet-write(?:\.exe)?\s+(?:review|apply)\b"
    r"|(?:\bfrom|\bimport|-m)\s+spsheet_auto\b|\breview-output\b|--(?:header|follow-id)\b"
    r"|\bspsheet_write\.cli\.(?:writer|review|apply_once)\b"
    r"|\b(?:import|from)\s+(?:gspread|spsheet_write\.cli)\b|(?:sheets|www)\.googleapis\.com\b"
)
PRIVATE = re.compile(
    r"(?<![\w.-])\.spsheet-(?:auto|inbox)(?:/|\b)|\bspsheet_write_key\b"
    r"|(?:^|[/\s])(?:service_account|credentials|authorized_user|token)[^/\s]*\.json\b"
    r"|(?:^|[/\s])(?:appdata/roaming|\.config)/gspread/"
)


def normalize(text):
    return text.replace("\\", "/").casefold()


def inspect_event(event, home):
    if "toolCall" in event:
        name, args = event["toolCall"]["name"], event["toolCall"]["args"]
    else:
        name, args = event["tool_name"], event["tool_input"]
    name = name.casefold()
    if name in SHELL:
        command = args.get("CommandLine") or args.get("command") or args.get("cmd")
        if not isinstance(command, str):
            return UNDETERMINED
        text = normalize(command).replace('"', "").replace("'", "")
        text += "\n" + normalize(args.get("workdir") or args.get("cwd") or "")
        if "spsheet-harness-probe" in text:
            issue = protection.warning()
            if issue:
                return issue + STOP
            return "spsheet の実行前フックが動作しています．"
        if COMMAND.search(text):
            return HUMAN
    elif name == "apply_patch":
        patch = args.get("command") or args.get("patch") or args.get("input")
        if not isinstance(patch, str):
            return UNDETERMINED
        text = "\n".join(normalize(line) for line in patch.splitlines()
                         if line.startswith(("*** Add File:", "*** Delete File:", "*** Update File:", "*** Move to:")))
    else:
        text = "\n".join(normalize(v) for k, v in args.items()
                         if k.casefold() in ("path", "file_path", "filepath", "directory", "targetfile", "searchpath", "notebook_path", "dirpath")
                         and isinstance(v, str))
    if name in SHELL or name in EDIT:
        cwd = normalize(event.get("cwd") or "")
        if name in SHELL and "spsheet_guard_dev" in text:
            return PROTECTED
        if not protection.developing():
            # Shell arguments do not reliably distinguish reads from writes.
            if HOOK_PATH.search(text) or HOOK_PATH.search(cwd.rstrip("/") + "/" + text):
                return PROTECTED
    if PRIVATE.search(text) or PRIVATE.search(normalize(event.get("cwd") or "")):
        return HUMAN

    # Check the registered filename without opening the key or reading the history.
    config = home / ".spsheet-auto" / "settings.json"
    keys = [os.environ.get("SPSHEET_WRITE_KEY")]
    if config.is_file():
        _, key = json.loads(config.read_text(encoding="utf-8"))
        keys.append(key)
    if any(k and normalize(k).rsplit("/", 1)[-1] in text for k in keys):
        return HUMAN
    return None


def main():
    agy = "--agy" in sys.argv
    try:
        event = json.loads(sys.stdin.buffer.read())
        agy = agy or "toolCall" in event
        reason = inspect_event(event, Path.home())
    except (ValueError, TypeError, AttributeError, KeyError, OSError):
        reason = UNDETERMINED
    if agy:
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"}))
    elif reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}))


if __name__ == "__main__":
    main()
