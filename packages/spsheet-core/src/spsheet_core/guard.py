"""PreToolUse checks shared by Codex, Claude Code and Antigravity.

Never print tool inputs or file contents.
"""
import json
import os
import re
import sys

from . import protection

STOP = (
    "この操作とそれに依存する作業を直ちに停止してください．"
    "再試行，別の手段での実行，制限の変更は禁止です．"
    "拒否された操作と理由をユーザーに伝え，人の対応を待ってください．"
)
HUMAN = "この操作は人だけが実行できます．" + STOP
PROBE_OK = "spsheet の実行前フックが動作しています．"
UNDETERMINED = "spsheet が操作を判定できなかったため，実行を拒否しました．" + STOP
PROTECTED = "実行前フックの本体と設定は通常利用中に参照・変更できません．" + STOP
SOURCE_LOCKED = "spsheet 本体のソースコードは通常利用中に変更できません．" + STOP
EDIT = {"write", "edit", "multiedit", "notebookedit", "write_file", "edit_file", "apply_patch"}
SOURCE = re.compile(r"(?<![\w.-])packages/[^/\s]+/src(?:/|\s|$)")
# Project names may contain spaces.
REVIEWED = re.compile(r"(?<![\w.-])(?:projects/[^/\n]+/reviewed(?:/|\s|$)|output/reviewed-cells[^/\n]*\.json)")
SHARED = re.compile(r"(?<![\w.-])projects/[^/\n]+/shared(?:/|\s|$)")
HOOK_PATH = re.compile(
    r"(?<![\w.-])(?:" + "|".join(re.escape(path) for path in protection.FILES)
    + r"|guard\.py|protection\.py)(?![\w.-])"
)
SHELL = {"bash", "powershell", "run_command", "exec_command"}
# Allow the checked request and plan entry points, never direct clients or management.
COMMAND = re.compile(
    r"(?<![\w-])spsheet-auto(?:\.exe|\.cmd|\.command)?(?=\s|$|[;&|])"
    r"|(?<![\w-])spsheet-write(?:\.exe)?\s+(?:review|apply|retry)\b"
    r"|(?<![\w-])spsheet-(?:read|get)(?:\.exe)?\s+(?:structure|review-cells)\b"
    r"|(?:\bfrom|\bimport|-m)\s+spsheet_(?:auto|get)\b|\breview-output\b|--(?:header|follow-id)\b"
    r"|\bspsheet_(?:receiver|write_key)\b|\bspsheet_core\.receiver\b"
    r"|\bspsheet_write\.(?:cli|engine|gui)\b|\bspsheet_core\.(?:google|access|permissions)\b"
    r"|\bfrom\s+spsheet_core\s+import\b[^\n;]*\b(?:google|access|permissions|receiver)\b"
    r"|\b(?:import|from)\s+(?:gspread|spsheet_write)\b|(?:sheets|www)\.googleapis\.com\b"
)
PRIVATE = re.compile(
    r"(?<![\w.-])\.spsheet-(?:auto|receiver)(?:/|\b)"
    r"|(?:^|[/\s])(?:service_account|credentials|authorized_user|token)[^/\s]*\.json\b"
    r"|(?:^|[/\s])(?:appdata/roaming|\.config)/gspread/"
)


def normalize(text):
    return text.replace("\\", "/").casefold()


def inspect_event(event):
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
            if protection.developing():
                return PROBE_OK + issue
            if issue:
                return issue + STOP
            return PROBE_OK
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
    cwd = normalize(event.get("cwd") or "")
    joined = cwd.rstrip("/") + "/" + text
    if name in SHELL and "spsheet_guard_dev" in text:
        return PROTECTED
    # Legacy exports have no publication record. New exports are read-only to the AI.
    for target in (text, joined, cwd):
        if REVIEWED.search(target) or ((name in SHELL or name in EDIT) and SHARED.search(target)):
            return HUMAN
    # Reads are blocked too: the AI uses hook files only while a human enables development.
    # shortcut: a search without a path (e.g. Grep over the repository) still reads them; block it only if that proves a problem.
    if not protection.developing():
        if HOOK_PATH.search(text) or HOOK_PATH.search(joined):
            return PROTECTED
        # Shell arguments do not reliably distinguish reads from writes; read sources with read tools.
        if (name in SHELL or name in EDIT) and (SOURCE.search(text) or SOURCE.search(joined)):
            return SOURCE_LOCKED
    # Custom filenames need the same protection as gspread's default key.
    key_name = normalize(os.environ.get("SPSHEET_WRITE_KEY", "")).rsplit("/", 1)[-1]
    if key_name and (key_name in text or key_name in cwd):
        return HUMAN
    if PRIVATE.search(text) or PRIVATE.search(cwd):
        return HUMAN
    return None


def main():
    agy = "--agy" in sys.argv
    try:
        event = json.loads(sys.stdin.buffer.read())
        agy = agy or "toolCall" in event
        reason = inspect_event(event)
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
