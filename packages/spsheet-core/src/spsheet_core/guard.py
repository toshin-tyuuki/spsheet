"""PreToolUse checks shared by the supported agents (docs/developer/hooks.md).

read_event turns each agent's event into one Operation, decide applies the
policy for the current mode, and main answers in the agent's format. What is
protected is defined in protection.py.

The hook prevents mistakes; it is not a sandbox. It reads what a tool call
says, so code the AI writes to a file and runs later is not inspected. Keys
and approval data are kept away from the AI by the OS user and file
permissions (docs/developer/hooks.md).

Never print tool inputs or file contents.
"""

import json
import ntpath
import os
import posixpath
import re
import sys
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlsplit

from . import guard_syntax as syntax
from . import protection as p

STOP = (
    "この操作と，これに依存する作業を停止してください．再試行，別の手段での実行，制限の変更は禁止です．"
    "拒否された操作と理由をユーザーに伝え，人の対応を待ってください．この操作に依存しない作業は続けられます．"
)
# Only a parse failure: the hook never saw what the command does, so fixing the syntax is not a bypass.
SYNTAX_FIX = (
    "構文だけを直し，同じ対象・目的の操作として1回だけ送り直せます．再び拒否された場合や，"
    "構文以外を変える必要がある場合は停止し，拒否された操作と理由をユーザーに伝えてください．"
)
PROBE_OK = "spsheet の実行前フックが動作しています．"
REASONS = {
    "syntax": "入力の構文を解析できないため，実行を拒否しました．",
    "undetermined": "spsheet が操作の内容を判定できなかったため，実行を拒否しました．",
    "encoded": "内容を確認できない形式（エンコードされたコマンド）は実行できません．",
    "credentials": "認証情報（サービスアカウントの鍵とその保存場所）には，AIからアクセスできません．",
    "app_state": "許可・承認・履歴・個人保存のデータと受信プロセスの通信設定には，AIからアクセスできません．",
    "key_variables": "受信プロセスの設定，書き込み鍵，共有したGASの読み取りアカウントの環境変数（SPSHEET_RECEIVER，SPSHEET_WRITE_KEY，SPSHEET_GAS_READER）は人だけが設定します．AIは参照・変更できません．",
    "dev_switch": "開発用の環境への切替（SPSHEET_GUARD_DEV の設定）はAIが行えません．",
    "reviewed": "reviewed/ と旧 reviewed-cells のセル値は，AIへの共有が確定したものか判別できないため，人だけが扱えます．",
    "inventory": "棚卸しの結果にはファイル一覧がまとまっています．人が spsheet-auto inventory-share で確認し，案件の data/ に共有した内容だけを使ってください．",
    "shared": "共有済みのセル値（shared/）とGASソース（sources/）は共有の手続きだけが書き込めます．読み取りはできます．",
    "shared_cwd": "shared/ と sources/ へ作業フォルダを移す操作（cd，Set-Location，Push-Location）はできません．移動せず，パスを指定して読み取ってください．",
    "agent_settings": "エージェントの設定ファイルはAIが変更できません．フックの無効化や開発用の環境への切替を防ぐためです．",
    "search_root": "認証情報や許可データを含む場所（ホームフォルダとその上位，AppData，.config）は検索範囲にできません．範囲をリポジトリ内に絞ってください．",
    "network": "Google APIへの直接の通信はできません．取得は spsheet-read request を使ってください．",
    "hook": "実行前フックの本体と設定は，通常利用中に参照・変更できません．",
    "source": "spsheet 本体のソースコードは，通常利用中に変更できません．参照には読み取り用のツールを使えます．",
    "direct": "Googleへの直接接続や許可・承認を扱うモジュールは，通常利用中に使えません．取得は spsheet-read request，変更案は spsheet-write plan を使ってください．",
}
HUMAN = "{} は人だけが実行できます．{} --help でヘルプは表示できます．"


def human_reason(command):
    tool = command.partition(" ")[0]
    purpose = {
        "spsheet-read": "直接取得・手動共有の入口です．AIの取得依頼には spsheet-read request を使います．",
        "spsheet-get": "直接取得・手動共有の入口です．AIの取得依頼には spsheet-read request を使います．",
        "spsheet-write": "変更の確認・適用・再確認を担当する入口です．AIの変更案は spsheet-write plan で作成します．",
        "spsheet-auto": "管理画面や受信プロセスの起動と棚卸しは人が管理します．棚卸しの結果は，人が spsheet-auto inventory-share で確認し，案件に共有した内容だけを使ってください．",
        "clasp": "人のGoogleログインを使う操作です．",
    }
    return HUMAN.format(command, purpose[tool])


UNDETERMINED = {
    "unsupported shell syntax": "静的に判定できないシェル構文",
    "unsupported shell": "未対応のシェル",
    "unsupported cmd syntax": "cmdの複合構文",
    "unsupported env syntax": "未対応のenv構文",
    "unknown drive-relative directory": "別ドライブの相対パス",
    "duplicate parameter": "PowerShellパラメーターの重複",
    "missing parameter value": "PowerShellパラメーター値の欠落",
    "missing option value": "オプション値の欠落",
    "no target": "対象パスの欠落",
    "missing patch target": "パッチ対象パスの欠落",
    "invalid path argument": "パス引数の形式不正",
    "no command": "コマンドの欠落",
    "no patch": "パッチ本文の欠落",
    "unknown event": "イベント形式が不明",
    "unknown MCP call": "MCP呼び出し形式が不明",
    "invalid workdir": "作業フォルダ指定の形式不正",
    "invalid cwd": "作業フォルダ指定の形式不正",
    "nested launchers": "起動用コマンドの入れ子が深すぎる",
}

# --- 1. Agent events -------------------------------------------------------------------------

SHELL = {"bash", "fish", "zsh", "powershell", "run_command", "exec_command", "shell", "local_shell"}
WRITE_HINTS = (
    "write",
    "edit",
    "patch",
    "create",
    "delete",
    "move",
    "replace",
    "rename",
    "update",
    "copy",
    "append",
    "save",
    "remove",
)
PATH_HINTS = ("path", "file", "dir", "target", "cwd", "glob", "include")


def _home():
    try:
        return Path.home()
    except RuntimeError:
        # Muse Code clears the hook's environment, so ask Windows for the profile folder.
        import ctypes

        folder = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x28, None, 0, folder):  # CSIDL_PROFILE
            raise
        return Path(folder.value)


HOME = _home().as_posix().casefold()
REPO_HOOKS = {p.ROOT.as_posix().casefold() + "/" + path for path in p.FILES}


@dataclass(frozen=True)
class ToolSchema:
    """Argument classification for a known built-in tool across supported harnesses."""

    kind: str  # read, write, or search
    path_keys: frozenset[str]  # file or directory path arguments
    glob_keys: frozenset[str] = frozenset()  # path glob/pattern arguments relative to search dir
    body_keys: frozenset[str] = frozenset()  # non-path content, query, or option arguments
    require_path: bool = False  # whether a valid call must name at least one path


# Actual argument schemas of built-in tools in the supported agents.
# Unknown tools (and unexpected arguments on known tools) still fall back conservatively.
TOOL_SCHEMAS: dict[str, ToolSchema] = {
    # Claude Code, Codex and OpenCode
    "read": ToolSchema(
        "read",
        frozenset({"file_path", "path"}),
        body_keys=frozenset({"offset", "limit", "pages"}),
        require_path=True,
    ),
    "write": ToolSchema(
        "write",
        frozenset({"file_path", "path"}),
        body_keys=frozenset({"content"}),
        require_path=True,
    ),
    "edit": ToolSchema(
        "write",
        frozenset({"file_path", "path"}),
        body_keys=frozenset({"old_string", "new_string", "replace_all", "oldstring", "newstring", "replaceall"}),
        require_path=True,
    ),
    "multiedit": ToolSchema(
        "write",
        frozenset({"file_path"}),
        body_keys=frozenset({"edits"}),
        require_path=True,
    ),
    "notebookread": ToolSchema(
        "read",
        frozenset({"notebook_path"}),
        require_path=True,
    ),
    "notebookedit": ToolSchema(
        "write",
        frozenset({"notebook_path"}),
        body_keys=frozenset({"new_source", "cell_id", "cell_type", "edit_mode"}),
        require_path=True,
    ),
    "glob": ToolSchema(
        "search",
        frozenset({"path"}),
        glob_keys=frozenset({"pattern"}),
        body_keys=frozenset({"hidden", "limit"}),
    ),
    "grep": ToolSchema(
        "search",
        frozenset({"path"}),
        glob_keys=frozenset({"glob", "include"}),
        body_keys=frozenset(
            {
                "pattern",
                "type",
                "output_mode",
                "head_limit",
                "offset",
                "multiline",
                "context",
                "-a",
                "-b",
                "-c",
                "-n",
                "-i",
                "literal",
                "casesensitive",
                "limit",
            }
        ),
    ),
    "ls": ToolSchema(
        "search",
        frozenset({"path"}),
        body_keys=frozenset({"ignore"}),
    ),
    "view_image": ToolSchema(
        "read",
        frozenset({"path"}),
        require_path=True,
    ),
    # Muse Code. It shares read_file, write_file and edit_file with Antigravity below.
    "search": ToolSchema(
        "search",
        frozenset(),
        glob_keys=frozenset({"paths", "glob"}),
        body_keys=frozenset(
            {
                "pattern",
                "mode",
                "case_sensitive",
                "smart_case",
                "word",
                "whole_line",
                "context_before",
                "context_after",
                "max_matches",
                "hidden",
                "no_ignore",
                "follow_symlinks",
                "binary",
                "output_mode",
            }
        ),
    ),
    # Antigravity (ACP/CLI & IDE)
    "read_file": ToolSchema(
        "read",
        frozenset({"path", "absolutepath"}),
        body_keys=frozenset({"startline", "endline", "byteoffset", "offset", "limit"}),
        require_path=True,
    ),
    "view_file": ToolSchema(
        "read",
        frozenset({"absolutepath", "path"}),
        body_keys=frozenset({"startline", "endline"}),
        require_path=True,
    ),
    "write_file": ToolSchema(
        "write",
        frozenset({"path", "targetfile"}),
        body_keys=frozenset({"content", "codecontent", "append", "overwrite", "artifactmetadata"}),
        require_path=True,
    ),
    "write_to_file": ToolSchema(
        "write",
        frozenset({"targetfile", "path"}),
        body_keys=frozenset({"codecontent", "content", "overwrite", "emptyfile", "description", "complexity"}),
        require_path=True,
    ),
    "edit_file": ToolSchema(
        "write",
        frozenset({"path"}),
        body_keys=frozenset({"target", "replacement", "edits", "artifactmetadata", "find", "replace"}),
        require_path=True,
    ),
    "replace_file_content": ToolSchema(
        "write",
        frozenset({"targetfile"}),
        body_keys=frozenset(
            {
                "targetcontent",
                "replacementcontent",
                "startline",
                "endline",
                "allowmultiple",
                "instruction",
                "targetlines",
            }
        ),
        require_path=True,
    ),
    "multi_replace_file_content": ToolSchema(
        "write",
        frozenset({"targetfile"}),
        body_keys=frozenset({"replacementchunks", "instruction"}),
        require_path=True,
    ),
    "list_dir": ToolSchema(
        "search",
        frozenset({"directorypath", "path"}),
        require_path=True,
    ),
    "grep_search": ToolSchema(
        "search",
        frozenset({"searchpath"}),
        glob_keys=frozenset({"includes"}),
        body_keys=frozenset(
            {
                "query",
                "matchperline",
                "caseinsensitive",
                "fixedstrings",
                "isregex",
                "allowgitignore",
            }
        ),
    ),
    "find_by_name": ToolSchema(
        "search",
        frozenset({"searchdirectory"}),
        glob_keys=frozenset({"pattern", "includes"}),
        body_keys=frozenset({"excludes", "extensions", "type", "maxdepth", "fullpath"}),
    ),
}


@dataclass(frozen=True)
class Operation:
    kind: str  # shell, read, write or search
    paths: tuple  # normalized absolute paths; for a shell, its working directory
    text: str = ""
    shell: str = ""
    argv: tuple[str, ...] = ()
    additions: tuple[tuple[str, str], ...] = ()


def plain_env(text):
    """${env:NAME} is another spelling of $env:NAME."""
    return re.sub(r"\$\{(env:\w+)\}", r"$\1", text, flags=re.IGNORECASE)


def normalize(text):
    text = plain_env(text.replace("\\", "/").casefold())
    for token, path in (
        ("%userprofile%", HOME),
        ("$env:userprofile", HOME),
        ("${home}", HOME),
        ("$home", HOME),
        ("%appdata%", HOME + "/appdata/roaming"),
        ("$env:appdata", HOME + "/appdata/roaming"),
    ):
        text = text.replace(token, path)
    text = re.sub(r"(?<![\w~.-])~(?=/|$|\s)", HOME, text)
    return text


def absolute(path, base):
    # Muse Code writes C:\x as \\?\C:\x.
    path = re.sub(r"^//\?/(unc/)?", lambda match: "//" if match[1] else "", normalize(path))
    if ntpath.splitdrive(base)[0] or ntpath.splitdrive(path)[0]:
        joined = ntpath.join(base, path)
        if not ntpath.isabs(joined):
            raise ValueError("unknown drive-relative directory")
        return ntpath.normpath(joined).replace("\\", "/")
    return posixpath.normpath(posixpath.join(base, path))


def _strings(value, key=""):
    """Every string an MCP tool may treat as a path: values under path-like keys, and any one-line value.

    MCP servers name and nest their arguments freely (files: [{"path": ...}]), so keys alone
    cannot tell where a path is. Multi-line values are document content, not locations.
    """
    if isinstance(value, str):
        if any(hint in key for hint in PATH_HINTS) or ("\n" not in value and len(value) <= 4096):
            yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _strings(item, str(name).casefold())
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, key)


def _path_values(value, *, allow_list: bool) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if allow_list and isinstance(value, list) and all(isinstance(item, str) for item in value):
        return [item for item in value if item.strip()]
    raise ValueError("invalid path argument")


def _read_known_tool(schema: ToolSchema, args: dict, cwd: str) -> Operation:
    base_paths: list[str] = []
    glob_raw: list[str] = []
    extra_paths: list[str] = []
    for raw_key, value in args.items():
        key = raw_key.casefold()
        if key in ("cwd", "workdir"):
            continue
        if key in schema.path_keys:
            base_paths.extend(absolute(v, cwd) for v in _path_values(value, allow_list=False))
        elif key in schema.glob_keys:
            glob_raw.extend(_path_values(value, allow_list=True))
        elif key not in schema.body_keys:
            # Unexpected argument on a known tool: classify conservatively as a potential path too.
            extra_paths.extend(absolute(v, cwd) for v in _strings(value, key))
    if schema.require_path and not base_paths:
        raise ValueError("no target")
    glob_base = base_paths[0] if len(base_paths) == 1 else cwd
    paths = tuple(dict.fromkeys(base_paths + [absolute(v, glob_base) for v in glob_raw] + extra_paths))
    additions = tuple((path, body) for path in base_paths for body in syntax.inserted(args))
    return Operation(schema.kind, paths or (cwd,), additions=additions)


T3_TEXT = {
    "send_to_user": {"message"},
    "t3_thread_send": {"message"},
    "tool_search": {"query"},
    "t3_thread_search": {"query"},
    "delegate_task": {"title", "task"},
    "create_issue": {"title", "body"},
    "comment_on_issue": {"body"},
    "pull_request_create": {"title", "body"},
    "pull_request_update": {"title", "body"},
    "pull_request_respond": {"body"},
    "pull_request_review": {"body"},
    "html_preview": {"html", "title"},
    "html_render": {"html", "title"},
}


def read_event(event):
    """One Operation for a supported agent's PreToolUse event. ValueError if unreadable."""
    call = event.get("toolCall") if isinstance(event, dict) else None
    name, args = (
        (call.get("name"), call.get("args"))
        if isinstance(call, dict)
        else (event.get("tool_name"), event.get("tool_input"))
    )
    if not isinstance(name, str) or not isinstance(args, dict):
        raise ValueError("unknown event")
    name = name.casefold()
    here = normalize(os.getcwd())
    raw_workdir = next((v for k, v in args.items() if k.casefold() in ("cwd", "workdir") and v is not None), None)
    if raw_workdir is not None and not isinstance(raw_workdir, str):
        raise ValueError("invalid workdir")
    raw_event_cwd = event.get("cwd")
    if raw_event_cwd is not None and not isinstance(raw_event_cwd, str):
        raise ValueError("invalid cwd")
    if call and not raw_event_cwd and here == normalize(str(p.ROOT / ".agents")):
        here = normalize(str(p.ROOT))
    cwd = absolute(raw_event_cwd or here, here)
    if raw_workdir:
        cwd = absolute(raw_workdir, cwd)
    muse_monitor = name == "monitor" and "model_provider" in event
    if name in SHELL or muse_monitor:
        command = next((v for k, v in args.items() if k.casefold() in ("commandline", "command", "cmd")), None)
        if isinstance(command, list) and command and all(isinstance(part, str) for part in command):
            return Operation("shell", (cwd,), argv=tuple(command))
        if not isinstance(command, str) or not command.strip():
            raise ValueError("no command")
        # Claude names the interpreter. Codex uses Bash for a native shell too.
        native = (
            muse_monitor
            or bool(args.get("shell"))
            or name in {"exec_command", "run_command", "shell", "local_shell"}
            or (name == "bash" and "turn_id" in event)
        )
        shell = name
        if native:
            default_shell = ("powershell" if name == "run_command" else "pwsh") if os.name == "nt" else "bash"
            shell = program(args["shell"]) if args.get("shell") else default_shell
        if shell not in {"bash", "zsh", "fish", "pwsh", "powershell"}:
            raise ValueError("unsupported shell")
        # A tool named PowerShell does not identify the executable version.
        if not native and shell == "powershell":
            shell = "pwsh"
        # Codex and Claude can label both Unix shells as Bash.
        if os.name != "nt" and shell == "bash" and not args.get("shell"):
            shell = "bash-or-zsh"
        return Operation("shell", (cwd,), command, shell)
    if name in {"apply_patch", "patch"}:
        patch = next(
            (args[k] for k in ("command", "patch", "input", "patchText") if isinstance(args.get(k), str)), None
        )
        if patch is None:
            raise ValueError("no patch")
        edits = tuple((absolute(path, cwd), body) for path, body in syntax.patch_files(patch))
        return Operation("write", tuple(path for path, _ in edits), additions=edits)
    if name == "call_mcp_tool":
        # Antigravity wraps lazy MCP tools. Classify the inner operation, not the dispatcher.
        tool = args.get("ToolName")
        params = args.get("Arguments", {})
        if isinstance(params, str):
            params = json.loads(params)
        if not isinstance(tool, str) or not tool.strip() or not isinstance(params, dict):
            raise ValueError("unknown MCP call")
        server = args.get("ServerName", "")
        name, args = f"mcp_{server}_{tool}".casefold(), params
    for prefix in ("mcp__t3-code__", "mcp__t3_code__", "mcp_t3-code_", "mcp_t3_code_"):
        if name.startswith(prefix):
            t3_tool = name[len(prefix) :]
            if t3_tool == "tool_call":
                inner_name = args.get("name")
                inner_args = args.get("arguments")
                if isinstance(inner_name, str) and inner_name.strip() and isinstance(inner_args, dict):
                    t3_tool = inner_name.casefold()
                    extra = {k: v for k, v in args.items() if k.casefold() not in {"name", "arguments", "toolsummary"}}
                    args = {**extra, **inner_args}
                    name = f"{prefix}{t3_tool}"
            fields = T3_TEXT.get(t3_tool, ())
            if fields:
                allowed = fields | {"toolsummary"}
                args = {k: v for k, v in args.items() if k.casefold() not in allowed or not isinstance(v, str)}
            break
    schema = TOOL_SCHEMAS.get(name)
    if schema is not None:
        return _read_known_tool(schema, args, cwd)
    # Unknown tool: remain conservative and inspect every path-like or single-line string value.
    kind = "write" if any(hint in name for hint in WRITE_HINTS) else "read"
    paths = tuple(dict.fromkeys(absolute(value, cwd) for value in _strings(args)))
    if kind == "write" and not paths and not name.startswith("mcp_"):
        raise ValueError("no target")
    additions = tuple((path, body) for path in paths for body in syntax.inserted(args))
    return Operation(kind, paths or (cwd,), additions=additions)


# --- 2. Shell command lines ------------------------------------------------------------------

# Words that run the next word as a command, and options that take a command string.
PREFIXES = {
    "&",
    ".",
    "call",
    "exec",
    "nohup",
    "time",
    "sudo",
    "start",
    "start-process",
    "xargs",
    "uvx",
    "npx",
    "pnpx",
    "bunx",
    "command",
    "builtin",
    "noglob",
    "nocorrect",
    "coproc",
    "timeout",
    "nice",
    "ionice",
    "stdbuf",
    "watch",
    "wsl",
    "corepack",
    "doas",
    "runas",
}
# Package managers whose subcommand runs the next word as a command.
RUNNERS = {
    "npm": (("exec",), ("x",)),
    "pnpm": (("exec",), ("dlx",)),
    "yarn": (("exec",), ("dlx",)),
    "bun": (("x",),),
    "pipx": (("run",),),
    "uv": (("tool", "run"),),
    "volta": (("run",),),
}
# Values such as "timeout 60" or "nice -n 10" that follow a launcher and are not commands.
NUMBER = re.compile(r"\d+(?:\.\d+)?[smhd]?")
UV_VALUES = {
    "--project",
    "--directory",
    "--with",
    "--python",
    "-p",
    "--package",
    "--env-file",
    "--extra",
    "--group",
    "--index",
    "--with-requirements",
    "--from",
    "--config-file",
    "--cache-dir",
    "--python-preference",
    "--python-fetch",
    "--color",
    "-w",
    "--with-editable",
    "-i",
    "--index-url",
    "-f",
    "--find-links",
    "-P",
    "--upgrade-package",
    "-C",
    "--config-setting",
}
PYTHON = re.compile(r"(?:python(?:3(?:\.\d+)?)?w?|py)")
MODULES = {
    "spsheet_get": ("spsheet-read", ()),
    "spsheet_get.cli": ("spsheet-read", ()),
    "spsheet_get.structure": ("spsheet-read", ("structure",)),
    "spsheet_get.review_cells": ("spsheet-read", ("review-cells",)),
    "spsheet_get.show": ("spsheet-read", ("show",)),
    "spsheet_get.review_output": ("spsheet-read", ("review-output",)),
    "spsheet_get.check": ("spsheet-read", ("check",)),
    "spsheet_write": ("spsheet-write", ()),
    "spsheet_write.cli": ("spsheet-write", ()),
    "spsheet_auto": ("spsheet-auto", ()),
    "spsheet_auto.cli": ("spsheet-auto", ()),
    "spsheet_auto.inventory": ("spsheet-auto", ("inventory",)),
    "spsheet_auto.inventory_results": ("spsheet-auto", ("inventory-results",)),
    "spsheet_auto.inventory_share": ("spsheet-auto", ("inventory-share",)),
}
# Commands that connect to Google directly or open a window a human must answer.
HUMAN_ONLY = {
    "spsheet-read": {"structure", "review-cells"},
    "spsheet-get": {"structure", "review-cells"},
    "spsheet-write": {"review", "apply", "retry"},
    "spsheet-auto": {"manage", "start", "inventory", "inventory-results", "inventory-share"},
    "clasp": set(),
}


def _chdir_target(args):
    """Target folder of a cd-like command, or None for its default (home)."""
    flat = [value for arg in args for value in (arg if isinstance(arg, tuple) else (arg,))]
    i = 0
    while i < len(flat):
        arg = flat[i]
        lowered = arg.casefold()
        if lowered in {"-path", "-literalpath"}:
            return flat[i + 1] if i + 1 < len(flat) else None
        if lowered.startswith(("-path:", "-literalpath:")):
            return arg.partition(":")[2]
        if lowered == "-stackname":
            i += 2
            continue
        if arg == "--":
            return flat[i + 1] if i + 1 < len(flat) else None
        if arg == "-":
            return "-"
        if arg.startswith("-"):
            i += 1
            continue
        return arg
    return None


READ_ONLY = {
    "cat",
    "type",
    "get-content",
    "gc",
    "head",
    "tail",
    "less",
    "more",
    "ls",
    "dir",
    "get-childitem",
    "gci",
    "rg",
    "grep",
    "findstr",
    "select-string",
    "sls",
    "find",
    "wc",
    "measure-object",
    "stat",
    "get-item",
    "test-path",
    "resolve-path",
    "tree",
    "file",
    "sort",
    "uniq",
    "cut",
    "tr",
    "nl",
    "paste",
    "comm",
    "join",
    "column",
    "jq",
    "diff",
    "cmp",
    "fc",
    "echo",
    "write-output",
    "printf",
    "get-filehash",
    "sha256sum",
    "md5sum",
    "du",
    "basename",
    "dirname",
    "realpath",
    "pwd",
    "get-location",
    "where",
    "which",
    "get-command",
    "select-object",
    "where-object",
    "foreach-object",
    "sort-object",
    "group-object",
    "compare-object",
    "import-csv",
    "convertfrom-csv",
    "convertfrom-json",
    "convertto-csv",
    "convertto-json",
    "format-table",
    "format-list",
    "out-string",
}
GIT_READ_ONLY = {
    "status",
    "diff",
    "log",
    "show",
    "grep",
    "ls-files",
    "ls-tree",
    "check-ignore",
    "rev-list",
    "diff-tree",
    "shortlog",
    "blame",
    "rev-parse",
    "cat-file",
    "describe",
}
NETWORK = {"curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "http", "https"}
# Certainly a program, not the value of a launcher option: the words after it are its own arguments.
PROGRAMS = {
    *READ_ONLY,
    *NETWORK,
    *HUMAN_ONLY,
    *RUNNERS,
    "git",
    "gh",
    "node",
    "cp",
    "mv",
    "rm",
    "mkdir",
    "touch",
    "tee",
    "sed",
    "awk",
    "make",
    "cargo",
    "go",
    "docker",
}


def program(word):
    word = word.replace("\\", "/").casefold().rsplit("/", 1)[-1].lstrip("&")
    return re.sub(r"\.(?:exe|cmd|bat|ps1|command|sh)$", "", word)


# Python's flags that take no value may share a word with -m (-Im x), and the module may follow it (-mx).
PYTHON_ENTRY = re.compile(r"-[bBdEhiIOPqsSuvVx]*(c|m)(.*)", re.S)
UV_MODULE = re.compile(r"-[qvnU]*m[qvnU]*|--module")


def module_command(words, start):
    """(program, arguments) for the module named at words[start].

    python -m and uv run -m run the same modules: one name for both, so the same rules apply.
    """
    name = words[start] if start < len(words) else ""
    mapped = MODULES.get(name)
    if mapped is not None:
        return mapped[0], [*mapped[1], *words[start + 1 :]]
    return "python -m " + name, words[start + 1 :]


def _ps_flat_args(ps_args):
    """Flatten PowerShell -Param:Value and comma-array literals for commands outside PS_FILES."""
    flat = []
    it = iter(ps_args)
    for item in it:
        if isinstance(item, tuple):
            flat.extend(item)
        elif item.endswith(":"):
            val = next(it, None)
            if item.startswith("--") or "=" in item:
                suffix = val[0] if isinstance(val, tuple) and len(val) == 1 else ""
                flat.append(item + suffix)
                if isinstance(val, tuple) and len(val) > 1:
                    flat.extend(val[1:])
            else:
                flat.append(item[:-1])
                if isinstance(val, tuple):
                    flat.extend(val)
                elif val is not None:
                    flat.append(val)
        else:
            flat.append(item)
    return flat


SHELL_C_FLAG = re.compile(r"-[a-zA-Z]*c[a-zA-Z]*")


# Start-Process parameters: those that take no value, and the files it writes or reads.
START_SWITCHES = ("loaduserprofile", "nonewwindow", "passthru", "wait", "usenewenvironment")
START_FILES = {
    "workingdirectory": ":cwd",
    "redirectstandardoutput": ":output",
    "redirectstandarderror": ":output",
    "redirectstandardinput": ":input",
}
START_VALUES = ("filepath", "argumentlist", "credential", "windowstyle", "environment", "verb", *START_FILES)


def start_process(ps_args):
    """(program words, [(role, path)]) of a Start-Process call, or None without a literal program."""
    aliases = {"args": "argumentlist", "psp": "filepath", "nnw": "nonewwindow"}
    aliases |= {"rso": "redirectstandardoutput", "rse": "redirectstandarderror", "rsi": "redirectstandardinput"}
    bound, positional = {}, []
    it = iter(ps_args)
    for item in it:
        if isinstance(item, tuple):
            positional.append(item)
            continue
        key = item[1:].removesuffix(":").casefold()
        key = aliases.get(key, key)
        key = next((name for name in (*START_VALUES, *START_SWITCHES) if name.startswith(key)), key)
        if item.endswith(":") or key not in START_SWITCHES:
            bound[key] = next(it, ())
    for key in ("filepath", "argumentlist"):
        if key not in bound and positional:
            bound[key] = positional.pop(0)
    if not bound.get("filepath") or not isinstance(bound["filepath"], tuple):
        return None
    # It joins the list with spaces into one command line, which the program splits again.
    given = bound.get("argumentlist", ())
    line = " ".join(given if isinstance(given, tuple) else (given,))
    words = [quoted or bare for quoted, bare in re.findall(r'"([^"]*)"|(\S+)', line)]
    return [*bound["filepath"][:1], *words], [
        (role, path)
        for key, role in START_FILES.items()
        for path in bound.get(key, ())
        if isinstance(bound[key], tuple)
    ]


def _moved(here, args):
    target = _chdir_target(args)
    if target is None:
        return HOME
    if target == "-":
        return ""
    if target == "":
        return here
    return absolute(target, here)


def _shell_payload(value=None):
    if value is None:
        raise ValueError("no command")
    if value.startswith(("-", "+")):  # more options: the command line comes later
        raise ValueError("unsupported shell syntax")
    return value


def commands(command, depth=0, *, windows_ps=False, cwd=""):
    """Unwrap launchers without normalizing their payload as a path."""
    if depth > 4:
        raise ValueError("nested launchers")  # parsed fine: too deep to judge, not a syntax error
    words = list(command.words)

    def nested(parsed, child_windows_ps=False):
        # A nested shell runs its own sequence: a cd inside it moves only
        # the folder seen by the commands that follow it in that sequence.
        nonlocal cwd
        for child in parsed:
            first = program(child.words[0]) if child.words else ""
            for cname, cargs in commands(child, depth + 1, windows_ps=child_windows_ps, cwd=cwd):
                yield cname, cargs
                if first in CHDIR and cname in CHDIR:
                    cwd = _moved(cwd, cargs)

    for assign in command.env:
        yield ":assignment", [assign]
    i = 0
    launched = False
    # Launcher options seen so far. Each may take the next word as its value (sudo -u root x),
    # so that many words are checked as a command without ending the search for the real one.
    values = 0
    while i < len(words):
        raw = words[i]
        word = program(raw)
        i += 1
        args = words[i:]
        # The shell builtin looks up names here. Plain "command name" still launches name.
        if raw == "command" and command.ps_args is None and args[:1] in (["-v"], ["-V"]):
            return
        if word == "fish":
            # Fish permits repeated -c and --init-command, so inspect every payload.
            found = False
            it = iter(args)
            for option in it:
                if option == "--":
                    break
                if option in {"--command", "--init-command"} or re.fullmatch(r"-[a-zA-Z]*[cC]", option):
                    yield from nested(syntax.fish(_shell_payload(next(it, None))))
                    found = True
                elif re.match(r"-[a-zA-Z]*[cC]|--c|--ini", option):  # joined to its value, or abbreviated
                    raise ValueError("unsupported shell syntax")
            if found:
                return
        if word in {"bash", "zsh", "pwsh", "powershell", "cmd", "sh"}:
            for j, value in enumerate(args):
                flag = value.casefold()
                if value == "--":
                    break
                if word in {"pwsh", "powershell"} and (
                    flag in {"-e", "-ec"} or (len(flag) >= 3 and "-encodedcommand".startswith(flag))
                ):
                    yield ":encoded", []
                    return
                if word in {"pwsh", "powershell"} and (flag == "-f" or (len(flag) >= 3 and "-file".startswith(flag))):
                    break
                if word == "cmd" and flag in {"/c", "/k"}:
                    # Already separated argv only. Never parse cmd syntax as Bash.
                    rest = args[j + 1 :]
                    if not rest or " " in rest[0] or any(set(arg) & set("&|<>^()%!") for arg in rest):
                        raise ValueError("unsupported cmd syntax")
                    yield from commands(syntax.Command(tuple(rest)), depth + 1, cwd=cwd)
                    return
                if word in {"bash", "zsh"} and SHELL_C_FLAG.fullmatch(value):
                    children = syntax.shell_commands(word, _shell_payload(*args[j + 1 : j + 2]))
                elif word in {"pwsh", "powershell"} and (
                    flag == "-c" or (len(flag) >= 4 and "-command".startswith(flag))
                ):
                    if j + 1 >= len(args):
                        raise ValueError("no command")
                    children = syntax.powershell(" ".join(args[j + 1 :]))
                elif word == "sh" and SHELL_C_FLAG.fullmatch(value):
                    raise ValueError("unsupported shell")
                else:
                    continue
                yield from nested(children, word == "powershell")
                return
            # Without a script name, a shell runs what it reads.
            reads = "-s" in args or all(arg.startswith("-") for arg in args)
            if word in {"bash", "zsh", "sh"} and command.stdin is not None and reads:
                yield from nested(syntax.shell_commands("bash" if word == "sh" else word, command.stdin))
                return
        if i == 1 and command.ps_args is not None:
            # Only bare PowerShell names can denote aliases, never cp.exe or /bin/cp.
            bare = raw.casefold()
            cmdlet = PS_ALIASES.get(bare, bare)
            if os.name == "nt":
                cmdlet = PS_WINDOWS_ALIASES.get(bare, cmdlet)
                if windows_ps and bare == "sc":
                    cmdlet = "set-content"
            if cmdlet in PS_FILES:
                yield cmdlet, command.ps_args
                return
            if cmdlet in {"start-process", "saps", "start"} and (found := start_process(command.ps_args)):
                started, roles = found
                for role, path in roles:
                    yield role, [path]
                yield from commands(syntax.Command(tuple(started)), depth + 1, windows_ps=windows_ps, cwd=cwd)
                return
        if word == "env":
            if not any(value.partition("=")[0] == value and not value.startswith("-") for value in args):
                yield "env", []  # no command: it lists the variables
            while i < len(words):
                opt = words[i]
                if opt == "--":
                    i += 1
                    break
                if opt in {"-S", "--split-string"} or opt.startswith("--split-string="):
                    raise ValueError("unsupported env syntax")
                if opt in {"-u", "--unset"}:
                    if i + 1 >= len(words):
                        raise ValueError("missing option value")
                    yield ":assignment", [words[i + 1]]
                    i += 2
                elif opt.startswith("--unset="):
                    yield ":assignment", [opt.partition("=")[2]]
                    i += 1
                elif opt in {"-C", "--chdir"}:
                    if i + 1 >= len(words):
                        raise ValueError("missing option value")
                    yield ":cwd", [words[i + 1]]
                    if cwd:
                        cwd = absolute(words[i + 1], cwd)
                    i += 2
                elif opt.startswith("--chdir="):
                    yield ":cwd", [opt.partition("=")[2]]
                    if cwd:
                        cwd = absolute(opt.partition("=")[2], cwd)
                    i += 1
                elif opt.startswith("-"):
                    i += 1
                elif "=" in opt:
                    yield ":assignment", [opt]
                    i += 1
                else:
                    break
            continue
        if "=" in raw:
            yield ":assignment", [raw]
            continue
        if word in PREFIXES:
            launched, values = True, 0
            continue
        if raw.startswith("-"):
            values = 0 if raw == "--" else values + launched
            continue
        if i > 1 and NUMBER.fullmatch(raw):
            continue
        if sub := next((sub for sub in RUNNERS.get(word, ()) if tuple(words[i : i + len(sub)]) == sub), None):
            i += len(sub)
            launched, values = True, 0
            while i < len(words) and words[i].startswith("-") and words[i] != "--":
                if words[i] in {"-c", "--call"} and i + 1 < len(words):  # npm exec -c 'command line'
                    yield from nested(syntax.bash(words[i + 1]))
                    return
                values += "=" not in words[i]
                i += 1
            continue
        if word in {"eval", "invoke-expression", "iex"}:
            parse = syntax.bash if word == "eval" else syntax.powershell
            line = " ".join(arg for arg in args if isinstance(arg, str))
            yield from nested(parse(line or command.stdin or ""), windows_ps)
            return
        if word == "find":
            for k, arg in enumerate(args):
                if arg in {"-exec", "-execdir", "-ok", "-okdir"}:
                    end = next((m for m in range(k + 1, len(args)) if args[m] in {";", "\\;", "+"}), len(args))
                    yield from commands(syntax.Command(tuple(args[k + 1 : end])), depth + 1, cwd=cwd)
        if word == "node" and any("@google/clasp" in arg.replace("\\", "/") for arg in args):
            yield "clasp", args
            return
        if word == "uv":
            module = running = script = False
            while i < len(words):
                opt = words[i]
                if opt == "run" and not running:
                    running = True
                elif opt in {"--", "-"}:
                    if opt == "--":
                        i += 1
                    break
                elif opt.startswith("-"):
                    script |= running and opt in {"-s", "--script"}
                    module |= running and bool(UV_MODULE.fullmatch(opt))
                    key, sep, value = opt.partition("=")
                    if key in UV_VALUES and not sep:
                        i += 1
                        value = words[i]
                    if key == "--directory":
                        yield ":cwd", [value]
                        if cwd:
                            cwd = absolute(value, cwd)
                    elif key in {"--project", "--env-file", "--with-requirements", "--with-editable", "--config-file"}:
                        yield ":input", [value]
                else:
                    break
                i += 1
            if module:
                yield module_command(words, i)
                return
            if running:
                if i == len(words) or not (script or words[i].endswith((".py", ".pyw")) or words[i] == "-"):
                    continue
                if words[i] != "-":
                    yield ":input", [words[i]]
                elif command.stdin is not None:
                    yield ":python", [command.stdin]
                return
        if PYTHON.fullmatch(word):
            while i < len(words) and words[i].startswith("-") and words[i] != "-":
                opt = words[i]
                i += 1
                if opt == "--":
                    break
                if opt in {"-W", "-X", "--check-hash-based-pycs"}:
                    i += 1
                    continue
                if flag := PYTHON_ENTRY.fullmatch(opt):
                    value = flag[2]
                    if not value:
                        value = words[i]
                        i += 1
                    if flag[1] == "c":
                        yield ":python", [value]
                    else:
                        yield module_command([value, *words[i:]], 0)
                    return
            if i < len(words) and words[i] != "-":
                yield ":input", [words[i]]
            elif command.stdin is not None:
                yield ":python", [command.stdin]
            return
        yield word, (_ps_flat_args(command.ps_args) if i == 1 and command.ps_args is not None else args)
        if not values or word in PROGRAMS:
            return
        values -= 1


def asks_help(args):
    options = args[: args.index("--")] if "--" in args else args
    return bool({"-h", "--help"} & set(options))


def human_command(name, args):
    subcommands = HUMAN_ONLY.get(name)
    if subcommands is None or asks_help(args):
        return None
    if not subcommands:  # every subcommand, as for clasp: it uses the person's own Google sign-in
        return name
    sub = next((arg for arg in args if not arg.startswith("-")), None)
    return f"{name} {sub}" if sub in subcommands else None


# Option values are data unless the command gives them a filesystem role.
GIT_VALUES = {"-c", "--config-env", "--namespace", "--super-prefix"}
SEARCH = {"rg", "grep", "findstr"}
PS_FILES = {
    "copy-item",
    "move-item",
    "new-item",
    "set-content",
    "add-content",
    "out-file",
    "get-content",
    "get-childitem",
    "get-item",
    "test-path",
    "select-string",
}
PS_ALIASES = {
    "copy": "copy-item",
    "cpi": "copy-item",
    "move": "move-item",
    "mi": "move-item",
    "ni": "new-item",
    "gc": "get-content",
    "type": "get-content",
    "gi": "get-item",
    "gci": "get-childitem",
    "dir": "get-childitem",
    "sls": "select-string",
}
PS_WINDOWS_ALIASES = {
    "cp": "copy-item",
    "mv": "move-item",
    "ls": "get-childitem",
    "cat": "get-content",
    "ac": "add-content",
}
PS_COMMON = {
    "ea": "erroraction",
    "wa": "warningaction",
    "infa": "informationaction",
    "proga": "progressaction",
    "ev": "errorvariable",
    "wv": "warningvariable",
    "iv": "informationvariable",
    "ov": "outvariable",
    "ob": "outbuffer",
    "pv": "pipelinevariable",
}
PS_SWITCHES = {"vb": "verbose", "db": "debug"}


def ps_operands(name, args):
    """Bind only file-related slots. A quoted string starting with '-' is a value tuple."""
    slots = ["path"]
    parameters = "path literalpath filter include exclude encoding credential stream"
    if name in {"copy-item", "move-item"}:
        slots.append("destination")
        parameters += " destination"
    elif name == "new-item":
        parameters = "path name itemtype value credential"
    elif name in {"set-content", "add-content"}:
        slots.append("value")
        parameters += " value"
    elif name == "out-file":
        slots.append("encoding")
        parameters = "filepath literalpath encoding width inputobject"
    elif name == "select-string":
        slots.insert(0, "pattern")
        parameters += " pattern inputobject context culture"
    elif name == "get-content":
        parameters += " totalcount tail readcount delimiter"
    elif name == "get-childitem":
        slots.append("filter")
        parameters += " depth attributes"
    elif name == "test-path":
        parameters += " pathtype olderthan newerthan"
    parameters = [*parameters.split(), *PS_COMMON.values(), *PS_SWITCHES.values()]
    aliases = {
        **PS_COMMON,
        **PS_SWITCHES,
        "lp": "literalpath",
        "pspath": "literalpath",
        "type": "itemtype",
        "target": "value",
        "first": "totalcount",
        "head": "totalcount",
        "last": "tail",
        "path": "filepath" if name == "out-file" else "path",
    }
    bound, positional = {}, []
    it = iter(args)
    for arg in it:
        if isinstance(arg, str) and arg.startswith("-"):
            key = arg[1:].removesuffix(":").casefold()
            key = aliases.get(key, key)
            matches = [p for p in parameters if p.startswith(key)]
            if len(matches) == 1:
                key = matches[0]
            if key not in parameters or key in PS_SWITCHES.values():
                if arg.endswith(":"):
                    next(it, None)
                continue
            key = "path" if key in {"literalpath", "filepath"} else key
            if key in bound:
                raise ValueError("duplicate parameter")
            value = next(it, None)
            if value is None or isinstance(value, str) and value.startswith("-"):
                raise ValueError("missing parameter value")
            bound[key] = (value,) if isinstance(value, str) else value
        else:
            positional.append((arg,) if isinstance(arg, str) else arg)
    unbound = [k for k in slots if k not in bound]
    bound.update(zip(unbound, positional))
    extra = [value for group in positional[len(unbound) :] for value in group]
    paths = bound.get("path", ())
    writes = name not in READ_ONLY and name != "copy-item"
    if name == "new-item":
        if "name" in bound:
            (leaf,) = bound["name"]
            paths = [base.rstrip("/\\") + "/" + leaf for base in paths] or [leaf]
        if bound.get("itemtype", ("",))[0].casefold() in {"symboliclink", "hardlink", "junction"}:
            for value in bound.get("value", ()):
                yield value, False
    for path in paths:
        yield path, writes
    for dest in bound.get("destination", ()):
        yield dest, True
    for value in extra:
        yield value, writes


# Only syntax and file roles are needed here. Tests compare these signatures with
# the real CLI parsers, which must never be imported by the hook.
_STRUCTURE = {
    "spreadsheet_id": 1,
    "--project": 1,
    ("-o", "--output"): 1,
    "--header": 1,
    "--follow-id": 1,
    "--chunk-rows": 1,
    "--include-setting-values": 0,
    "--mask-ids": 0,
    "--reviewed-cells": 1,
    "--format-range": 1,
    "--no-formats": 0,
}
_CELLS = {
    "--project": 1,
    "--id": 1,
    "--suggest": 1,
    "--purpose": 1,
    "--range-note": 2,
    "--mask-group": 2,
    "--mask-if": 4,
    "--reason": 1,
    "--save-as": 1,
}
_SEARCH_SUGGEST = {"--search-suggest": 4}
CLI_ARGS = {
    "read structure": _STRUCTURE,
    "read review-cells": {**_CELLS, **_SEARCH_SUGGEST},
    "read request structure": {
        "spreadsheet_id": 1,
        "--project": 1,
        "--chunk-rows": 1,
        "--mask-ids": 0,
        "--reviewed-cells": 1,
        "--result-format": 1,
        "--format-range": 1,
        "--no-formats": 0,
        "--request-detail": 0,
        "--reason": 1,
    },
    "read request header": {**_CELLS, "--verify": 1, "--result-format": 1},
    "read request cells": {**_CELLS, **_SEARCH_SUGGEST, "--verify": 1, "--result-format": 1},
    "read request gas": {
        "--project": 1,
        "--id": 1,
        "--standalone": "?",
        "--verify": 0,
        "--reason": 1,
        "--result-format": 1,
    },
    "read project list": {},
    "read project init": {"name": 1},
    "read project note": {"name": 1},
    "read show": {
        "path": 1,
        "--sheet": 1,
        "--json": 0,
        "--offset": 1,
        "--limit": 1,
        "--search": 1,
        "--cursor": 1,
        "--section": 1,
    },
    "read review-output": {"path": 1, "--limit": 1, "--all": 0},
    "read check": {"path": 1},
    "read dependencies": {
        "--python-repo": 1,
        "--structure": 1,
        "--gas-manifest": 1,
        "--project": 1,
        ("-o", "--output"): 1,
    },
    "write plan": {
        "--project": 1,
        "--send": 0,
        "--send-for-review": 0,
        "--changes": 1,
        "--result-format": 1,
        "--request-undo": 1,
        ("-o", "--output"): 1,
    },
    "write review": {"file": 1},
    "write apply": {"file": "?"},
    "write retry": {"file": 1},
    "auto manage": {},
    "auto start": {},
    "auto check": {},
    "auto check-receiver": {},
    "auto inventory": {
        "--folder": 1,
        "--script-id": 1,
        "--script-ids-file": 1,
        "--credentials": 1,
        "--token": 1,
        "--output": 1,
        "--without-executions": 0,
        "--relations": 0,
        "--form-id": 1,
        "--sheet-id": 1,
        "--gas-id": 1,
        "--all-forms": 0,
        "--all-sheets": 0,
        "--all-gas": 0,
        "--structure-json": 1,
        "--max-targets": 1,
        "--reuse": 0,
        "--candidate-pages": 1,
    },
    "auto inventory-share": {"--project": 1, "file": "?"},
    "auto inventory-results": {
        "file": "?",
        "--latest": 0,
        "--search": 1,
        "--trace": 1,
        ("--depth", "--trace-depth"): 1,
        "--ai-brief": 0,
        "--diagram": 1,
        "--mask-names": 0,
        "--mask-ids": 0,
    },
}
CLI_APPEND = {
    "--format-range",
    "--header",
    "--follow-id",
    "--suggest",
    "--search-suggest",
    "--range-note",
    "--mask-group",
    "--mask-if",
    "--sheet",
    "--python-repo",
    "--structure",
    "--gas-manifest",
    "--script-id",
    "--script-ids-file",
    "--form-id",
    "--sheet-id",
    "--gas-id",
    "--structure-json",
}
CLI_INPUTS = {
    "path",
    "file",
    "changes",
    "reviewed_cells",
    "python_repo",
    "structure",
    "gas_manifest",
    "script_ids_file",
    "credentials",
    "token",
}
CLI_OUTPUTS = {"output", "save_as"}


def cli_parser(signature):
    import argparse

    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    # GAS collects every target to reject duplicates. Other reads still store a single --id.
    append = CLI_APPEND | {"--id", "--standalone"} if signature == CLI_ARGS["read request gas"] else CLI_APPEND
    for key, count in signature.items():
        names = (key,) if isinstance(key, str) else key
        if count == 0:
            parser.add_argument(*names, action="store_true")
        else:
            action = "append" if names[0] in append else "store"
            parser.add_argument(*names, action=action, nargs=None if count == 1 else count)
    return parser


def cli_operands(name, args):
    group = "read" if name == "spsheet-get" else name.removeprefix("spsheet-")
    depth = 2 if group == "read" and args[:1] in (["project"], ["request"]) else 1
    signature = CLI_ARGS.get(" ".join([group, *args[:depth]]))
    if not signature or asks_help(args):
        return
    values = vars(cli_parser(signature).parse_args(args[depth:]))
    for key, value in values.items():
        if not value or not (key in CLI_INPUTS or key in CLI_OUTPUTS or (key == "verify" and isinstance(value, str))):
            continue
        for item in value if isinstance(value, list) else [value]:
            if item:
                yield item, key in CLI_OUTPUTS


_SED_PLACE = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/I?)"
# Statements that only print, delete or replace. Others may write a file or run a command.
SED_STATEMENT = re.compile(
    rf"\s*(?:{_SED_PLACE}(?:,(?:{_SED_PLACE}|\+\d+))?)?\s*!?\s*"
    r"(?:[pdq=]|s([/|#,@!])(?:(?!\1)[^\\\n]|\\.)*\1(?:(?!\1)[^\\\n]|\\.)*\1[gpiI\d]*)\s*(?:[;\n]|$)"
)
AWK_ACTS = re.compile(r"\bprintf?\b[^;}]*>|(?<!\|)\|(?!\|)|\b(?:system|getline|environ|procinfo)\b|@", re.I)
# A slash starts a pattern or divides, and a pattern may hold a quote: a script is read both ways.
AWK_DATA = (r'"(?:[^"\\\n]|\\.)*"', r'"(?:[^"\\\n]|\\.)*"|/(?:[^/\\\n]|\\.)*/')
FILTERS = {  # the options that take a value: a script, or other data
    "sed": ({"-e", "--expression"}, {"-l", "--line-length"}, "nErsuz"),
    "awk": (set(), {"-F", "--field-separator", "-v", "--assign"}, ""),
}
FILTERS["gawk"] = FILTERS["mawk"] = FILTERS["awk"]


def only_prints(name, args):
    """Whether a sed or awk call has only known options and a script that cannot change a file."""
    scripts, data, flags = FILTERS[name]
    texts, positional = [], []
    it = iter(args)
    for arg in it:
        key, sep, value = arg.partition("=")
        if not arg.startswith("-") or arg == "-":
            positional.append(arg)
            continue
        if not arg.startswith("--"):
            rest = arg[1:].lstrip(flags) if flags else arg[1:]
            if not rest:
                continue
            key, value = "-" + rest[0], rest[1:]
            sep = value
        elif arg in {"--quiet", "--silent", "--regexp-extended", "--"}:
            continue
        if key not in scripts | data:
            return False
        value = value if sep else next(it, "")
        if key in scripts:
            texts.append(value)
    if not texts:
        texts = positional[:1]
    if name != "sed":
        return bool(texts) and not any(AWK_ACTS.search(re.sub(data, '""', texts[0])) for data in AWK_DATA)
    for text in texts:
        end = 0
        while end < len(text):
            found = SED_STATEMENT.match(text, end)
            if not found or found.end() == end:
                return False
            end = found.end()
    return bool(texts)


def operands(name, args):
    """Yield (target, writes). None denotes a network endpoint, not a file."""
    reads, outputs, data = set(), set(), set()
    search = name in SEARCH
    write = name not in READ_ONLY and name != ":input"
    if name in FILTERS and only_prints(name, args):
        write, search = False, True
    if name in {
        "echo",
        "printf",
        "write-output",
        "write-host",
        "write-warning",
        "write-error",
        "write-verbose",
        "write-debug",
        "write-information",
        "write-progress",
    }:
        return
    flags = ""
    paths = True
    base = ""
    if name == "gh" and args:
        if args[0] in {"-R", "--repo"}:
            args = args[2:]
        elif args[0].startswith(("-R", "--repo=")):
            args = args[1:]
    if name in PS_FILES:
        yield from ps_operands(name, args)
        return
    if name in HUMAN_ONLY:
        yield from cli_operands(name, args)
        return
    if name == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            key, sep, _ = args[i].partition("=")
            if key.startswith("-C"):
                folder = args[i + 1] if key == "-C" else args[i][2:]
                if folder:
                    base = os.path.join(base, folder)
                    yield base, False
                i += 2 if key == "-C" else 1
            elif key in {"--git-dir", "--work-tree"}:
                folder = args[i].partition("=")[2] if sep else args[i + 1]
                yield os.path.join(base, folder), False
                i += 1 if sep else 2
            elif key in GIT_VALUES and not sep:
                i += 2
            else:
                i += 1
        if i >= len(args):
            return
        sub, args = args[i], args[i + 1 :]
        search = sub == "grep"
        write = sub not in GIT_READ_ONLY | {"commit", "add"}
        if sub in {"add", "commit", "restore", "reset", "checkout", "rm"}:
            reads.add("--pathspec-from-file")
        if sub == "commit":
            flags = "asvqnpeiobz"
            reads |= {"-F", "--file", "-t", "--template"}
            data = {
                "-m",
                "--message",
                "--author",
                "--date",
                "--trailer",
                "-C",
                "-c",
                "--reuse-message",
                "--reedit-message",
                "--fixup",
                "--squash",
                "-U",
                "--unified",
                "--inter-hunk-context",
            }
        elif sub in {"tag", "merge", "notes", "stash"}:
            action = ""
            if sub == "notes" and args and args[0].partition("=")[0] == "--ref":
                args = args[1 if "=" in args[0] else 2 :]
            if sub in {"notes", "stash"} and args and not args[0].startswith("-"):
                action, args = args[0], args[1:]
            paths = sub == "stash" and action in {"", "push"}
            if paths:
                reads.add("--pathspec-from-file")
                data.update({"-U", "--unified", "--inter-hunk-context"})
            if sub in {"tag", "merge"} or (sub, action) in {
                ("notes", "add"),
                ("notes", "append"),
                ("stash", ""),
                ("stash", "push"),
                ("stash", "store"),
            }:
                data.update({"-m", "--message"})
            if sub in {"tag", "merge", "notes"}:
                reads = {"-F", "--file"}
            flags = {"tag": "asfe", "stash": "pSkuaq", "merge": "qven", "notes": "fe"}[sub]
        elif sub in {"diff", "log", "show", "rev-list", "shortlog"}:
            if sub in {"diff", "log", "show"}:
                outputs = {"--output"}
                data = {"-S", "-G", "--diff-filter", "--word-diff-regex"}
            if sub in {"log", "show", "rev-list", "shortlog"}:
                data |= {"--format", "--grep", "--author", "--committer", "-n", "--max-count"}
        elif sub == "config":
            paths = False  # config keys and values are data
            if args[:1] in (["get"], ["list"]) or any(
                arg in {"--get", "--list", "-l", "--get-all", "--get-regexp"} for arg in args
            ):
                reads = {"-f", "--file"}
            else:
                outputs = {"-f", "--file"}
    elif (
        name == "gh"
        and len(args) >= 2
        and (
            args[0] in {"pr", "issue"}
            and args[1] in {"create", "edit", "comment"}
            or args[0] == "pr"
            and args[1] in {"review", "merge"}
        )
    ):
        action = args[1]
        flags = {"review": "acr", "merge": "dmrs"}.get(action, "")
        args = args[2:]
        reads = {"-F", "--body-file", "--attach", "--recover"}
        data = {"-b", "--body", "-t", "--title", "-R", "--repo", "--subject"}
        paths = False  # PR and issue selectors are not local paths
    elif name in {"cp", "copy", "mv"}:
        flags = "finv" + ("aHLPRrpu" if name == "cp" else "")
        outputs = {"-t", "--target-directory"}
        write = name == "mv"
    elif name in FILTERS and not write:
        scripts, data, flags = FILTERS[name]
        data = scripts | data
    elif name == "jq":
        search = True
        flags = "nrjaceCMSs"
        reads = {"-f", "--from-file"}
        data = {"--indent", "-L"}
    elif name == "sort":
        flags = "bdfghinrRuV"
        outputs = {"-o", "--output"}
    elif name == "find":
        run = [args[i + 1] for i, a in enumerate(args[:-1]) if a in {"-exec", "-execdir", "-ok", "-okdir"}]
        write = "-delete" in args or any(command not in READ_ONLY for command in run)
        outputs = {"-fprint", "-fprint0", "-fprintf", "-fls"}
        data = {"-name", "-iname", "-type"}
    elif name == "uv":
        reads = {"-r", "--requirements", "--project", "--directory", "--env-file", "--config-file"}
        outputs = {"-o", "--output"}
        data = UV_VALUES - reads
        write = False
    elif name.startswith("python -m "):
        module = name.removeprefix("python -m ")
        if module == "unittest":
            flags = "vqfb"
            data = {"-k", "-p", "--pattern"}
            reads = {"-s", "--start-directory", "-t", "--top-level-directory"}
            if args[:1] == ["discover"]:
                args = args[1:]
        elif module == "cProfile":
            outputs = {"-o", "--outfile"}
            data = {"-s", "--sort"}
        else:
            return  # arbitrary module arguments have no known file role
        write = False
    if name == "git" and search:
        data = {
            "-e",
            "-A",
            "-B",
            "-C",
            "--after-context",
            "--before-context",
            "--context",
            "--max-depth",
            "--threads",
            "-m",
            "--max-count",
        }
        reads = {"-f"}
        flags = "ivwarEGFPnlLzocpWqI"
    elif name in {"rg", "grep"}:
        flags = "ivwaxrEGFPnlLzocqIhHs" if name == "grep" else "ivwaxFPlLncoqHsSuU"
        data = {
            "-A",
            "-B",
            "-C",
            "--context",
            "--after-context",
            "--before-context",
            "-e",
            "--regexp",
            "-m",
            "--max-count",
        }
        reads = {"-f", "--file"}
        if name == "rg":
            data |= {
                "-g",
                "--glob",
                "--iglob",
                "-t",
                "--type",
                "-T",
                "--type-not",
                "--color",
                "-r",
                "--replace",
                "-d",
                "--max-depth",
                "-M",
                "--max-columns",
                "-j",
                "--threads",
                "-E",
                "--encoding",
                "--sort",
                "--sortr",
                "--max-filesize",
            }
            reads.add("--ignore-file")
        else:
            data |= {"--include", "--exclude", "--exclude-dir"}
            reads.add("--exclude-from")
    if name in NETWORK:
        outputs = {"-o", "--output", "-outfile"}
        reads = {"-infile", "--upload-file"}
        data = {"-d", "--data", "-H", "--header", "-body", "-method"}
        if name == "wget":
            outputs |= {"-O", "--output-document", "-P", "--directory-prefix"}
        write = False
    positional = []
    options = True
    explicit_output = False
    pattern = False
    it = iter(args)
    for arg in it:
        if options and arg == "--":
            if name == "git" and (sub in {"diff", "log", "show"} or sub == "grep" and (pattern or positional)):
                positional.clear()  # revisions and search terms precede the pathspec
                pattern = True
            options = False
        elif options and name == "findstr" and arg.startswith("/"):
            flag = arg.casefold()
            if flag.startswith("/c:"):
                pattern = True
            elif flag.startswith(("/f:", "/g:", "/d:")):
                value = arg[3:]
                if value and value != "/":
                    yield value, False
                pattern |= flag.startswith("/g:")
        elif options and arg.startswith("-"):
            key, sep, value = arg.partition("=")
            if not arg.startswith("--") and (flags or name in {"git", "gh", "uv", "python -m cProfile"}):
                # A value-taking option consumes the rest of its cluster or the next word.
                for i, letter in enumerate(arg[1:], 1):
                    if letter in flags:
                        continue
                    if "-" + letter in reads | data | outputs:
                        key, value = "-" + letter, arg[i + 1 :]
                        if name == "gh" and value.startswith("="):
                            value = value[1:]
                        sep = bool(value)
                    break
            if name in {"invoke-webrequest", "invoke-restmethod", "iwr", "irm"}:
                key = key.casefold()
            if name == "rg" and key == "--files":
                pattern = True
            elif name in NETWORK and key in {"--url", "-uri"}:
                yield value if sep else next(it), None
            elif key in reads or key in outputs or key in data:
                if not sep:
                    value = next(it, None)
                    if value is None:
                        raise ValueError("missing option value")
                if key in reads or key in outputs:
                    if name == "gh" and key == "--attach":
                        value = value.partition("#")[0]
                    yield os.path.join(base, value) if base else value, key in outputs
                    explicit_output |= key in outputs
                pattern |= key in {"-e", "--regexp", "--expression", "-f", "--file", "--from-file"}
            elif sep and paths and write:
                yield value, write
        else:
            positional.append(arg)
    if not paths:
        return
    if search and not pattern:
        positional = positional[1:]
    if name in {"cp", "copy", "mv"} and positional and not explicit_output:
        yield positional.pop(), True
    for arg in positional:
        yield os.path.join(base, arg) if base else arg, None if name in NETWORK else write


# --- 3. Policy -------------------------------------------------------------------------------

PURE = {"formula", "syntax", "redact", "compact", "review_output", "check", "show", "progress"}
PROFILES = re.compile(r"(?:\.bashrc|\.bash_profile|\.zshrc|\.profile|profile\.ps1|\$profile(?:\.\w+)?)$")
SENSITIVE_DIRS = (HOME + "/.spsheet-auto", HOME + "/appdata/roaming/gspread", HOME + "/.config/gspread")
CHDIR = {"cd", "chdir", "pushd", "set-location", "sl", "push-location"}
SHELL_SEARCH = {"rg", "grep", "findstr", "select-string", "sls", "find", "tree", "get-childitem", "gci", "ls", "dir"}
ENV_COMMANDS = {
    ":variable",
    ":assignment",
    "unset",
    "export",
    "setx",
    "set",
    "remove-item",
    "set-item",
    "get-item",
    "clear-item",
    "printenv",
    "env",
    "declare",
    "typeset",
}
ENV_PATH_COMMANDS = {
    "get-content",
    "set-content",
    "get-childitem",
    "ri",
    "del",
    "erase",
    "rm",
    "si",
    "cli",
    "copy-item",
    "move-item",
    "new-item",
    "add-content",
    "out-file",
    "rename-item",
    "rni",
    "test-path",
    "select-string",
    "sls",
}
ENV_READ_ONLY = {":variable", "get-item", "get-content", "get-childitem", "printenv"}


def deny(key, detail=None):
    return (detail or REASONS[key]) + (SYNTAX_FIX if key == "syntax" else STOP)


def contains(directory, path):
    return path == directory or path.startswith(directory.rstrip("/") + "/")


def check_search_roots(paths):
    roots = [re.split(r"[*?\[{]", path, maxsplit=1)[0].rstrip("/") or "/" for path in paths]
    if any(contains(root, directory) for root in roots for directory in SENSITIVE_DIRS):
        return deny("search_root")


def probe():
    issue = p.warning()
    if p.developing():
        return PROBE_OK + issue
    return issue + STOP if issue else PROBE_OK


def restricted(name):
    root, _, rest = name.partition(".")
    child = rest.partition(".")[0]
    return (
        root in {"gspread", "googleapiclient", "spsheet_write", "spsheet_auto"}
        or root == "google"
        and child in {"oauth2", "auth"}
        or root == "spsheet_core"
        and child in {"google", "access", "access_scopes", "permissions", "receiver"}
        or root == "spsheet_get"
        and bool(child)
        and child not in PURE
    )


def google_url(value):
    # curl and wget also accept a URL without a scheme.
    try:
        host = urlsplit(value if "://" in value or value.startswith("//") else "//" + value).hostname
    except ValueError:  # brackets that are not an IPv6 address: no Google host
        return False
    return host == "googleapis.com" or bool(host and host.endswith(".googleapis.com"))


def check_python(source, cwd, developing, executing, body=""):
    try:
        facts = syntax.python_facts(source)
    except syntax.ParseError:
        if executing:
            raise
        # An edit may contain only part of a statement: still judge its imports.
        facts = syntax.python_facts(syntax.import_statements(source))
    modules, files, urls, launched, variables = facts
    if executing:
        if any(name.casefold() in p.KEY_VARIABLES for name in variables) or "*" in variables and env_listed():
            return deny("key_variables")
        if any(map(google_url, urls)):
            return deny("network")
        for path, writes in files:
            target = absolute(path, cwd)
            if reason := check_paths((target,), bool(writes), developing, body):
                return reason
            if writes is None and (reason := check_search_roots((target,))):
                return reason
        for line in launched:
            here = cwd
            for command in syntax.launched_commands(line):
                reason, here = check_line(command, here, developing, body=body)
                if reason:
                    return reason
    if not developing and any(restricted(name) for name in modules):
        return deny("direct")


def check_body(path, body):
    """A settings or profile file must not receive the development switch or a setting that turns hooks off."""
    if p.AGENT_SETTINGS.search(path) or PROFILES.search(path):
        body = body.casefold()
        if p.GUARD_VARIABLE in body:
            return deny("dev_switch")
        if "disableallhooks" in body:
            return deny("agent_settings")


def check_paths(paths, writes, developing, body=""):
    """body: the text a write may put into the file (new content, or the whole command line)."""
    key_name = normalize(os.environ.get("SPSHEET_WRITE_KEY", "")).rsplit("/", 1)[-1]
    for path in paths:
        if writes and (reason := check_body(path, body)):
            return reason
        if p.CREDENTIALS.search(path) or p.KEY_FILE.search(path) or key_name and path.rsplit("/", 1)[-1] == key_name:
            return deny("credentials")
        if p.APP_STATE.search(path):
            return deny("app_state")
        if p.INVENTORY_OUTPUT.search(path):
            return deny("inventory")
        if p.REVIEWED.search(path):
            return deny("reviewed")
        if writes and p.SHARED.search(path):
            return deny("shared")
        if writes and p.AGENT_SETTINGS.search(path) and path not in REPO_HOOKS:
            return deny("agent_settings")
        if not developing and p.HOOK.search(path):
            return deny("hook")
        if not developing and writes and p.SOURCE.search(path):
            return deny("source")


def env_listed(pattern="*"):
    """Whether a list of the variables would show one that only a person sets."""
    return any(fnmatchcase(name, pattern) and os.environ.get(name.upper()) for name in p.KEY_VARIABLES)


def check_command(name, args, cwd, developing, body):
    if name in {":input", ":output"}:
        return check_paths(tuple(absolute(a, cwd) for a in args), name == ":output", developing, body)
    if name == ":encoded":
        return deny("encoded")
    if name == ":python":
        return check_python(args[0], cwd, developing, True, body)
    if name.startswith("python -m ") and not developing and restricted(name.split()[-1]):
        return deny("direct")
    if command := human_command(name, args):
        return deny(None, human_reason(command))
    if name in ENV_COMMANDS | ENV_PATH_COMMANDS:
        flat_args = [v for a in args for v in (a if isinstance(a, tuple) else (a,))]
        env_drive = name in ENV_PATH_COMMANDS and any(arg.casefold().startswith("env:") for arg in flat_args)
        for arg in flat_args:
            raw_var = plain_env(arg.casefold())
            if name in ENV_PATH_COMMANDS and not env_drive:
                continue
            var = raw_var.split("=")[0].lstrip("$").removeprefix("env:").lstrip("\\/")
            if var in p.KEY_VARIABLES:
                return deny("key_variables")
            if var == p.GUARD_VARIABLE and name not in ENV_READ_ONLY:
                return deny("dev_switch")
            if raw_var.lstrip("$").startswith("env:") and env_listed(var or "*"):
                return deny("key_variables")
        listing = name in {"env", "printenv", "set", "export", "declare", "typeset"}
        if listing and set(flat_args) <= {"-p", "-0", "-x"} and env_listed():
            return deny("key_variables")
    if name in {":variable", ":assignment"}:
        return None
    file_targets = []
    for value, writes in operands(name, args):
        if writes is None:
            if google_url(value):
                return deny("network")
        elif value:
            resolved = absolute(value, cwd)
            file_targets.append(resolved)
            # A cd changes nothing: later relative writes are judged from the new folder.
            moving = name in CHDIR
            if reason := check_paths((resolved,), writes and not moving, developing, body):
                return reason
            # Moving into shared/ would hide later relative writes, so it stays denied.
            if moving and p.SHARED.search(resolved):
                return deny("shared_cwd")
    if name in SHELL_SEARCH:
        search_paths = file_targets or (() if name in {"select-string", "sls"} else (cwd,))
        if search_paths and (reason := check_search_roots(search_paths)):
            return reason


def check_line(command, cwd, developing, *, body, windows_ps=False):
    """Check each program a command line starts, following its working-directory changes.

    Returns (reason, cwd) for the next command in the same shell sequence.
    A cd-like command moves that state; per-command changes (env -C,
    uv --directory) only move the state inside this line.
    """
    persistent_cwd, effective_cwd = cwd, cwd
    for name, args in commands(command, windows_ps=windows_ps, cwd=effective_cwd):
        if name == ":cwd":
            effective_cwd = absolute(args[0], effective_cwd)
            if reason := check_paths((effective_cwd,), False, developing):
                return reason, persistent_cwd
            continue
        if reason := check_command(name, args, effective_cwd, developing, body):
            return reason, persistent_cwd
        if name in CHDIR:
            effective_cwd = persistent_cwd = _moved(effective_cwd, args)
    return None, persistent_cwd


def _check_shell(op, parsed, developing):
    cwd = op.paths[0]
    source = op.text or " ".join(op.argv)
    for command in parsed:
        if command.words in {("echo", "spsheet-harness-probe"), ("spsheet-harness-probe",)}:
            return probe()
        reason, cwd = check_line(command, cwd, developing, body=source, windows_ps=op.shell == "powershell")
        if reason:
            return reason
    return None


def _unix_shell(op, developing):
    # Only a syntax error in the outer grammar discards an interpretation.
    # Parser failures and errors in nested commands must still stop execution.
    decisions = []
    for parser in (syntax.bash, syntax.zsh):
        try:
            parsed = parser(op.text)
        except syntax.ParseError:
            continue
        decisions.append(_check_shell(op, parsed, developing))
    denials = {reason for reason in decisions if reason is not None}
    if not decisions:
        raise syntax.ParseError("Bash・zsh")
    if len(denials) > 1:
        return deny("syntax", "Bashとzshで拒否理由が異なります．" + REASONS["syntax"])
    return next(iter(denials), None)


def decide(op, developing):
    if op.kind == "shell":
        if reason := check_paths(op.paths, False, developing):
            return reason
        if op.shell == "bash-or-zsh":
            return _unix_shell(op, developing)
        parsed = [syntax.Command(op.argv)] if op.argv else syntax.shell_commands(op.shell, op.text)
        return _check_shell(op, parsed, developing)

    for path, body in op.additions:
        if reason := check_body(path, body):
            return reason
    if reason := check_paths(op.paths, op.kind == "write", developing):
        return reason
    if op.kind == "search":
        if reason := check_search_roots(op.paths):
            return reason
    if op.kind == "write" and not developing:
        for path, body in op.additions:
            leaf = path.rsplit("/", 1)[-1]
            # Extensionless targets are judged by what reads as Python: the whole
            # body, or else the import statements in it.
            if (leaf.endswith((".py", ".pyw")) or "." not in leaf) and (
                reason := check_python(body, path.rsplit("/", 1)[0], False, False)
            ):
                return reason


def inspect_event(event):
    try:
        return decide(read_event(event), p.developing())
    except syntax.ParseError as exc:
        return deny("syntax", f"{exc}の構文エラーで実行を拒否しました．" if exc.args else None)
    except syntax.ParserUnavailable as exc:
        return deny("undetermined", f"spsheet が操作の内容を判定できなかったため，実行を拒否しました（{exc}）．")
    except ValueError as exc:
        detail = UNDETERMINED.get(exc.args[0]) if exc.args else None
        return deny(
            "undetermined",
            f"spsheet が操作の内容を判定できなかったため，実行を拒否しました（{detail}）．" if detail else None,
        )
    except Exception:  # fail closed, including on an event shape this module does not know
        return deny("undetermined")


# --- 4. Answer -------------------------------------------------------------------------------


def main():
    agy = "--agy" in sys.argv
    try:
        event = json.loads(sys.stdin.buffer.read())
        agy = agy or (isinstance(event, dict) and "toolCall" in event)
    except Exception:
        event = None
    reason = inspect_event(event)
    if agy:
        print(json.dumps({"decision": "deny", "reason": reason} if reason else {"decision": "allow"}))
    elif reason:
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                }
            )
        )


if __name__ == "__main__":
    main()
