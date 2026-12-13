"""PreToolUse checks shared by Codex, Claude Code and Antigravity.

Inspect only the requested tool arguments. Never print inputs or file contents.
"""
import json
import os
from pathlib import Path
import re
import sys

HUMAN = "spsheet の設定・履歴・鍵と適用画面は人が扱います．"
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
            return HUMAN
        text = normalize(command).replace('"', "").replace("'", "")
        text += "\n" + normalize(args.get("workdir") or args.get("cwd") or "")
        if "spsheet-harness-probe" in text:
            return "spsheet の実行前フックが動作しています．"
        if COMMAND.search(text):
            return HUMAN
    elif name == "apply_patch":
        text = "\n".join(normalize(line) for line in args["command"].splitlines()
                         if line.startswith(("*** Add File:", "*** Delete File:", "*** Update File:", "*** Move to:")))
    else:
        text = "\n".join(normalize(v) for k, v in args.items()
                         if k.casefold() in ("path", "file_path", "filepath", "directory", "targetfile", "searchpath", "notebook_path", "dirpath")
                         and isinstance(v, str))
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
        reason = "spsheet の操作を判定できませんでした．"
    if agy:
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"}))
    elif reason:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}))


if __name__ == "__main__":
    main()
