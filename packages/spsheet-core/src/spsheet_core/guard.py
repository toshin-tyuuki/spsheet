"""PreToolUse checks shared by Codex, Claude Code and Antigravity.

read_event turns each agent's event into one Operation, decide applies the
policy for the current mode, and main answers in the agent's format. What is
protected is defined in protection.py.

The hook prevents mistakes; it is not a sandbox. It reads what a tool call
says, so code the AI writes to a file and runs later is not inspected. Keys
and approval data are kept away from the AI by the OS user and file
permissions (docs/developer/hooks.md).

Never print tool inputs or file contents.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys

from . import protection as p

STOP = (
    "この操作と，これに依存する作業を停止してください．再試行，別の手段での実行，制限の変更は禁止です．"
    "拒否された操作と理由をユーザーに伝え，人の対応を待ってください．この操作に依存しない作業は続けられます．"
)
PROBE_OK = "spsheet の実行前フックが動作しています．"
REASONS = {
    "hardlink": "複数のハードリンクを持つファイルは，別名の保護状態を確認できないため操作できません．",
    "undetermined": "spsheet が操作の内容を判定できなかったため，実行を拒否しました．",
    "encoded": "内容を確認できない形式（エンコードされたコマンド）は実行できません．",
    "credentials": "認証情報（サービスアカウントの鍵とその保存場所）には，AIからアクセスできません．",
    "app_state": "許可・承認・履歴・個人保存のデータと受信方式の通信設定には，AIからアクセスできません．",
    "key_variables": "受信方式と書き込み鍵の環境変数（SPSHEET_RECEIVER，SPSHEET_WRITE_KEY）は人だけが設定します．AIは参照・変更できません．",
    "dev_switch": "開発用の環境への切替（SPSHEET_GUARD_DEV の設定）はAIが行えません．",
    "reviewed": "旧 reviewed/ のセル値は人が共有したか判別できないため，人だけが扱えます．",
    "shared": "共有済みのセル値（shared/）とGASソース（sources/）は共有の手続きだけが書き込めます．読み取りはできます．",
    "agent_settings": "エージェントの設定ファイルはAIが変更できません．フックの無効化や開発用の環境への切替を防ぐためです．",
    "search_root": "認証情報や許可データを含む場所（ホームフォルダとその上位，AppData，.config）は検索範囲にできません．範囲をリポジトリ内に絞ってください．",
    "network": "Google APIへの直接の通信はできません．取得は spsheet-read request を使ってください．",
    "hook": "実行前フックの本体と設定は，通常利用中に参照・変更できません．",
    "source": "spsheet 本体のソースコードは，通常利用中に変更できません．参照には読み取り用のツールを使えます．",
    "direct": "Googleへの直接接続や許可・承認を扱うモジュールは，通常利用中に使えません．取得は spsheet-read request，変更案は spsheet-write plan を使ってください．",
}
HUMAN = "{} は人だけが実行できます（Googleへの直接接続か人の確認を伴う操作です）．--help でヘルプは表示できます．"

# --- 1. Agent events -------------------------------------------------------------------------

SHELL = {"bash", "powershell", "run_command", "exec_command", "shell", "local_shell"}
WRITE_HINTS = ("write", "edit", "patch", "create", "delete", "move", "replace", "rename", "update", "copy", "append", "save", "remove")
PATH_HINTS = ("path", "file", "dir", "target", "cwd", "glob", "include")
PATCH_TARGETS = ("*** Add File:", "*** Delete File:", "*** Update File:", "*** Move to:")
HOME = Path.home().as_posix().casefold()
REPO_HOOKS = {p.ROOT.as_posix().casefold() + "/" + path for path in p.FILES}


@dataclass(frozen=True)
class ToolSchema:
    """Argument classification for a known built-in tool across supported harnesses."""
    kind: str                                 # read, write, or search
    path_keys: frozenset[str]                 # file or directory path arguments
    glob_keys: frozenset[str] = frozenset()   # path glob/pattern arguments relative to search dir
    body_keys: frozenset[str] = frozenset()   # non-path content, query, or option arguments
    require_path: bool = False                # whether a valid call must name at least one path


# Actual argument schemas of built-in tools in Claude Code, Codex and Antigravity.
# Unknown tools (and unexpected arguments on known tools) still fall back conservatively.
TOOL_SCHEMAS: dict[str, ToolSchema] = {
    # Claude Code & Codex
    "read": ToolSchema(
        "read", frozenset({"file_path"}),
        body_keys=frozenset({"offset", "limit", "pages"}), require_path=True,
    ),
    "write": ToolSchema(
        "write", frozenset({"file_path"}),
        body_keys=frozenset({"content"}), require_path=True,
    ),
    "edit": ToolSchema(
        "write", frozenset({"file_path"}),
        body_keys=frozenset({"old_string", "new_string", "replace_all"}), require_path=True,
    ),
    "multiedit": ToolSchema(
        "write", frozenset({"file_path"}),
        body_keys=frozenset({"edits"}), require_path=True,
    ),
    "notebookread": ToolSchema(
        "read", frozenset({"notebook_path"}), require_path=True,
    ),
    "notebookedit": ToolSchema(
        "write", frozenset({"notebook_path"}),
        body_keys=frozenset({"new_source", "cell_id", "cell_type", "edit_mode"}), require_path=True,
    ),
    "glob": ToolSchema(
        "search", frozenset({"path"}), glob_keys=frozenset({"pattern"}),
    ),
    "grep": ToolSchema(
        "search", frozenset({"path"}), glob_keys=frozenset({"glob"}),
        body_keys=frozenset({
            "pattern", "type", "output_mode", "head_limit", "offset",
            "multiline", "context", "-a", "-b", "-c", "-n", "-i",
        }),
    ),
    "ls": ToolSchema(
        "search", frozenset({"path"}), body_keys=frozenset({"ignore"}),
    ),
    "view_image": ToolSchema(
        "read", frozenset({"path"}), require_path=True,
    ),
    # Antigravity (ACP/CLI & IDE)
    "read_file": ToolSchema(
        "read", frozenset({"path", "absolutepath"}),
        body_keys=frozenset({"startline", "endline", "byteoffset"}), require_path=True,
    ),
    "view_file": ToolSchema(
        "read", frozenset({"absolutepath", "path"}),
        body_keys=frozenset({"startline", "endline"}), require_path=True,
    ),
    "write_file": ToolSchema(
        "write", frozenset({"path", "targetfile"}),
        body_keys=frozenset({"content", "codecontent", "append", "overwrite", "artifactmetadata"}),
        require_path=True,
    ),
    "write_to_file": ToolSchema(
        "write", frozenset({"targetfile", "path"}),
        body_keys=frozenset({"codecontent", "content", "overwrite", "emptyfile", "description", "complexity"}),
        require_path=True,
    ),
    "edit_file": ToolSchema(
        "write", frozenset({"path"}),
        body_keys=frozenset({"target", "replacement", "edits", "artifactmetadata"}),
        require_path=True,
    ),
    "replace_file_content": ToolSchema(
        "write", frozenset({"targetfile"}),
        body_keys=frozenset({
            "targetcontent", "replacementcontent", "startline", "endline",
            "allowmultiple", "instruction", "targetlines",
        }),
        require_path=True,
    ),
    "multi_replace_file_content": ToolSchema(
        "write", frozenset({"targetfile"}),
        body_keys=frozenset({"replacementchunks", "instruction"}),
        require_path=True,
    ),
    "list_dir": ToolSchema(
        "search", frozenset({"directorypath", "path"}), require_path=True,
    ),
    "grep_search": ToolSchema(
        "search", frozenset({"searchpath"}), glob_keys=frozenset({"includes"}),
        body_keys=frozenset({
            "query", "matchperline", "caseinsensitive", "fixedstrings", "isregex", "allowgitignore",
        }),
    ),
    "find_by_name": ToolSchema(
        "search", frozenset({"searchdirectory"}), glob_keys=frozenset({"pattern", "includes"}),
        body_keys=frozenset({"excludes", "extensions", "type", "maxdepth", "fullpath"}),
    ),
}


@dataclass(frozen=True)
class Operation:
    kind: str     # shell, read, write or search
    paths: tuple  # normalized absolute paths; for a shell, its working directory
    text: str     # normalized command line, or the content a write puts in place
    local_paths: tuple[Path, ...] = ()  # explicit targets before case folding


def normalize(text):
    text = text.replace("\\", "/").casefold()
    for token, path in (("%userprofile%", HOME), ("$env:userprofile", HOME), ("${home}", HOME), ("$home", HOME),
                        ("%appdata%", HOME + "/appdata/roaming"), ("$env:appdata", HOME + "/appdata/roaming")):
        text = text.replace(token, path)
    text = re.sub(r"(?<![\w~.-])~(?=/|$|\s)", HOME, text)
    # Collapse ./ and name/../ so that a/../a/reviewed still reads as a/reviewed.
    previous = None
    while previous != text:
        previous = text
        text = re.sub(r"(?<![^/\s'\"])\./", "", text)
        text = re.sub(r"(?<![^/\s'\"])(?!\.\./)[^/\s'\"]+/\.\./", "", text)
    return text


def absolute(path, base):
    path = normalize(path)
    if not re.match(r"(?:[a-z]:)?/", path):
        path = base.rstrip("/") + "/" + path
    return posixpath.normpath(path)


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


def _read_known_tool(schema: ToolSchema, args: dict, cwd: str, local_cwd: Path) -> Operation:
    local_paths = []
    base_paths: list[str] = []
    glob_raw: list[str] = []
    extra_paths: list[str] = []
    content: list[str] = []
    for raw_key, value in args.items():
        key = raw_key.casefold()
        if key in ("cwd", "workdir"):
            continue
        if key in schema.path_keys:
            for v in _path_values(value, allow_list=False):
                base_paths.append(absolute(v, cwd))
                local_paths.append(local_cwd / v)
        elif key in schema.glob_keys:
            glob_raw.extend(_path_values(value, allow_list=True))
        elif key in schema.body_keys:
            content.append(json.dumps(value, ensure_ascii=False))
        else:
            # Unexpected argument on a known tool: classify conservatively as a potential path too.
            extra_paths.extend(absolute(v, cwd) for v in _strings(value, key))
            content.append(json.dumps(value, ensure_ascii=False))
    if schema.require_path and not base_paths:
        raise ValueError("no target")
    glob_base = base_paths[0] if len(base_paths) == 1 else cwd
    paths = tuple(dict.fromkeys(base_paths + [absolute(v, glob_base) for v in glob_raw] + extra_paths))
    return Operation(schema.kind, paths or (cwd,), normalize("\n".join(content)), tuple(local_paths))


def read_event(event):
    """One Operation for a Codex, Claude Code or Antigravity PreToolUse event. ValueError if unreadable."""
    call = event.get("toolCall") if isinstance(event, dict) else None
    name, args = (call.get("name"), call.get("args")) if isinstance(call, dict) else (event.get("tool_name"), event.get("tool_input"))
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
    cwd = absolute(raw_workdir or raw_event_cwd or here, here)
    local_cwd = Path.cwd() / (raw_workdir or raw_event_cwd or ".")
    if name in SHELL:
        command = next((v for k, v in args.items() if k.casefold() in ("commandline", "command", "cmd")), None)
        if isinstance(command, list) and all(isinstance(part, str) for part in command):
            command = " ".join(command)
        if not isinstance(command, str):
            raise ValueError("no command")
        return Operation("shell", (cwd,), normalize(command))
    if name == "apply_patch":
        patch = next((args[k] for k in ("command", "patch", "input") if isinstance(args.get(k), str)), None)
        if patch is None:
            raise ValueError("no patch")
        raw_targets = [line.split(":", 1)[1].strip() for line in patch.splitlines() if line.startswith(PATCH_TARGETS)]
        if not raw_targets or any(not target for target in raw_targets):
            raise ValueError("no target")
        paths = tuple(absolute(target, cwd) for target in raw_targets)
        return Operation("write", paths, normalize(patch), tuple(local_cwd / t for t in raw_targets))
    if name == "call_mcp_tool":
        # Antigravity wraps lazy MCP tools. Classify the inner operation, not the dispatcher.
        tool = args.get("ToolName")
        params = args.get("Arguments", {})
        if isinstance(params, str):
            params = json.loads(params)
        if not isinstance(tool, str) or not tool.strip() or not isinstance(params, dict):
            raise ValueError("unknown MCP call")
        name, args = "mcp_" + tool.casefold(), params
    if name.startswith("mcp_") or name == "read_resource":
        # MCP tools can read or publish local files. Without a known schema, check every location-like value.
        kind = "write" if any(hint in name for hint in WRITE_HINTS) else "read"
        paths = tuple(dict.fromkeys(absolute(value, cwd) for value in _strings(args)))
        return Operation(kind, paths or (cwd,), normalize(json.dumps(args, ensure_ascii=False)))
    schema = TOOL_SCHEMAS.get(name)
    if schema is not None:
        return _read_known_tool(schema, args, cwd, local_cwd)
    # Unknown tool: remain conservative and inspect every path-like or single-line string value.
    kind = "write" if any(hint in name for hint in WRITE_HINTS) else "read"
    paths = tuple(dict.fromkeys(absolute(value, cwd) for value in _strings(args)))
    if kind == "write" and not paths:
        raise ValueError("no target")
    return Operation(kind, paths or (cwd,), normalize(json.dumps(args, ensure_ascii=False)))


# --- 2. Shell command lines ------------------------------------------------------------------

SEPARATOR = re.compile(r"\|\||&&|[;|\n(){}`]|\$\(")
TOKEN = re.compile(r"'[^']*'|\"[^\"]*\"|[^\s'\"]+")
# Words that run the next word as a command, and options that take a command string.
PREFIXES = {"&", ".", "call", "exec", "env", "nohup", "time", "sudo", "start", "start-process", "open", "command",
            "xargs", "uvx", "cmd", "bash", "sh", "zsh", "pwsh", "powershell"}
NESTED = {"-c", "/c", "/k", "-command", "-argumentlist", "iex", "invoke-expression", "eval"}
UV_VALUES = {"--project", "--directory", "--with", "--python", "-p", "--package", "--env-file", "--extra",
             "--group", "--index", "--with-requirements", "--from", "--config-file", "--cache-dir",
             "--python-preference", "--python-fetch", "--color"}
PYTHON = re.compile(r"(?:python(?:3(?:\.\d+)?)?w?|py)")
MODULES = {"spsheet_get": "spsheet-read", "spsheet_get.cli": "spsheet-read", "spsheet_write": "spsheet-write",
           "spsheet_write.cli": "spsheet-write", "spsheet_auto": "spsheet-auto", "spsheet_auto.cli": "spsheet-auto"}
# Commands that connect to Google directly or open a window a human must answer.
HUMAN_ONLY = {"spsheet-read": {"structure", "review-cells"}, "spsheet-get": {"structure", "review-cells"},
              "spsheet-write": {"review", "apply", "retry"}, "spsheet-auto": {"manage", "start"}}
READ_ONLY = {"cat", "type", "get-content", "gc", "head", "tail", "less", "more", "ls", "dir", "get-childitem", "gci",
             "rg", "grep", "findstr", "select-string", "sls", "find", "wc", "measure-object", "stat", "get-item",
             "test-path", "resolve-path", "tree", "file", "sort", "uniq", "diff", "fc", "echo", "write-output",
             "printf", "get-filehash", "sha256sum", "pwd", "get-location", "where", "which", "get-command",
             "select-object", "where-object", "foreach-object", "format-table", "format-list", "out-string"}
GIT_READ_ONLY = {"status", "diff", "log", "show", "grep", "ls-files", "blame", "rev-parse", "cat-file", "describe"}
NETWORK = {"curl", "wget", "invoke-webrequest", "iwr", "invoke-restmethod", "irm", "http", "https"}
REDIRECT = re.compile(r"(?<![\d=<-])>{1,2}(?!\s*(?:&|\$null|/dev/null|nul(?![\w.])))")
ENCODED = re.compile(r"(?:^|\s)-(?:e|ec|enc|encodedcommand)\s+[a-z0-9+/=]{16,}")


def program(word):
    word = word.rsplit("/", 1)[-1].lstrip("&")
    return re.sub(r"\.(?:exe|cmd|bat|ps1|command|sh)$", "", word)


# Python's flags that take no value may share a word with -m (-Im x), and the module may follow it (-mx).
PYTHON_MODULE = re.compile(r"-[bdehiopqsuvx]*m(\S*)")
UV_MODULE = re.compile(r"-[a-z]*m|--module")


def module_command(words, start):
    """(program, arguments) for the module named at words[start].

    python -m and uv run -m run the same modules: one name for both, so the same rules apply.
    """
    name = words[start] if start < len(words) else ""
    return MODULES.get(name, "python -m " + name), words[start + 1:]


def commands(text, depth=0):
    """Yield (program, arguments) for each simple command, including -c strings."""
    for segment in SEPARATOR.split(text):
        tokens = TOKEN.findall(segment)
        for before, token in zip(tokens, tokens[1:]):
            if before in NESTED and token[:1] in "'\"" and depth < 4:
                yield from commands(token[1:-1], depth + 1)
        words = [token.strip("'\"") for token in tokens]
        i = 0
        while i < len(words):
            raw = words[i]
            word = program(raw)
            if raw in NESTED or not word or word in PREFIXES or raw.startswith("-") or raw.isdigit() or "=" in raw:
                i += 1
            elif word == "uv":
                j = i + 1
                while j < len(words) and words[j].startswith("-"):
                    j += 2 if words[j] in UV_VALUES and "=" not in words[j] else 1
                if j < len(words) and words[j] == "run":
                    i = j + 1
                    module = False
                    while i < len(words) and words[i].startswith("-"):
                        module |= bool(UV_MODULE.fullmatch(words[i]))
                        i += 2 if words[i] in UV_VALUES and "=" not in words[i] else 1
                    if module:  # uv run -m NAME: the first word after the options is a module
                        yield module_command(words, i)
                        break
                else:
                    yield word, words[i + 1:]
                    break
            elif PYTHON.fullmatch(word) and (flag := next(
                    (k for k in range(i + 1, len(words)) if PYTHON_MODULE.fullmatch(words[k])), None)) is not None:
                inline = PYTHON_MODULE.fullmatch(words[flag])[1]
                yield module_command([inline] + words[flag + 1:], 0) if inline else module_command(words, flag + 1)
                break
            else:
                yield word, words[i + 1:]
                break


def human_command(name, args):
    subcommands = HUMAN_ONLY.get(name)
    if subcommands is None or {"-h", "--help"} & set(args):
        return None
    sub = next((arg for arg in args if not arg.startswith("-")), None)
    return f"{name} {sub}" if sub in subcommands else None


GIT_VALUES = {"-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}


def _is_reader(name, args):
    if name == "git":
        idx = 0
        while idx < len(args):
            arg = args[idx]
            if arg == "--config-env" or arg.startswith("--config-env="):
                return False
            if arg == "-c" and idx + 1 < len(args) and "=" in args[idx + 1]:
                return False
            if arg.startswith("-c") and "=" in arg:
                return False
            if arg.startswith("-"):
                idx += 2 if arg in GIT_VALUES and "=" not in arg else 1
                continue
            return arg in GIT_READ_ONLY
        return False
    if name == "sort":
        return not any(a in ("-o", "--output") or a.startswith(("-o", "--output=")) for a in args)
    if name == "find":
        return not any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls")
                       for a in args)
    return name in READ_ONLY


def reads_only(text, found):
    """Whether a command line only reads: every program is a reader and nothing is redirected to a file."""
    if not found or REDIRECT.search(text):
        return False
    return all(_is_reader(name, args) for name, args in found)


# --- 3. Policy -------------------------------------------------------------------------------

GUARD_SET = re.compile(r"(?<!\$env:)(?<!\$)(?<!\$\{)(?<!%)" + p.GUARD_VARIABLE + r"|" + p.GUARD_VARIABLE + r"\}?%?\s*=")
# normalize() turns the backslash in JSON-escaped quotes into a slash.
DYNAMIC_IMPORT = r"""\b(?:import_module|__import__)\s*\(\s*/?['"]"""
GSPREAD_LOGIN = re.compile(
    r"""(?:\bgspread|""" + DYNAMIC_IMPORT + r"""gspread/?['"]\s*\))\s*\.\s*service_account\s*\("""
)
DIRECT = re.compile(
    r"(?:\b(?:import|from)\s+|" + DYNAMIC_IMPORT + r")"
    r"(?:gspread|googleapiclient|google\.(?:oauth2|auth)|spsheet_write|spsheet_auto)\b"
    r"|\bspsheet_(?:write|auto)\.\w|\bspsheet_core\.(?:google|access|permissions|receiver)\b"
    r"|\bfrom\s+spsheet_core\s+import\b[^\n;]*\b(?:google|access|permissions|receiver)\b"
    r"|\bspsheet_get\.(?!(?:formula|syntax|redact|compact|review_output|check|show|progress)\b)\w"
    r"|googleapis\.com"
)
FROM_GET = re.compile(r"\bfrom\s+spsheet_get\s+import\s+\(?([\w\s,]+)")
PURE = {"formula", "syntax", "redact", "compact", "review_output", "check", "show", "progress"}
PROFILES = re.compile(r"(?:\.bashrc|\.bash_profile|\.zshrc|\.profile|profile\.ps1)$")
SENSITIVE_DIRS = (HOME + "/.spsheet-auto", HOME + "/appdata/roaming/gspread", HOME + "/.config/gspread")


def deny(key, detail=None):
    return (detail or REASONS[key]) + STOP


def direct_code(text):
    return bool(DIRECT.search(text)) or any(
        name.strip() not in PURE for names in FROM_GET.findall(text) for name in names.split(",") if name.strip())


def contains(directory, path):
    return path == directory or path.startswith(directory.rstrip("/") + "/")


def probe():
    issue = p.warning()
    if p.developing():
        return PROBE_OK + issue
    return issue + STOP if issue else PROBE_OK


def _has_hardlinks(path: Path) -> bool:
    # Avoid probing UNC paths and device namespaces.
    if path.drive.startswith("\\\\"):
        raise ValueError("non-local target")
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink > 1


def decide(op, developing):
    """The denial message for an operation, or None to allow it."""
    shell = op.kind == "shell"
    found = list(commands(op.text)) if shell else []
    if shell and "spsheet-harness-probe" in op.text:
        return probe()
    if shell and ENCODED.search(op.text):
        return deny("encoded")
    # Targets are the paths a tool names; for a shell, the whole command line.
    targets = op.paths + ((op.text,) if shell else ())
    writes = op.kind == "write" or (shell and not reads_only(op.text, found))
    key_name = normalize(os.environ.get("SPSHEET_WRITE_KEY", "")).rsplit("/", 1)[-1]

    # Both modes: credentials, approval data, the human-only switches and released data.
    if any(p.CREDENTIALS.search(t) or (key_name and key_name in t) for t in targets) or \
            any(p.KEY_FILE.search(path) for path in op.paths):
        return deny("credentials")
    if shell and any(p.KEY_FILE.search(token.strip("'\"")) for token in TOKEN.findall(op.text)):
        return deny("credentials")
    if any(p.APP_STATE.search(t) for t in targets):
        return deny("app_state")
    if shell and any(variable in op.text for variable in p.KEY_VARIABLES):
        return deny("key_variables")
    if shell and GUARD_SET.search(op.text):
        return deny("dev_switch")
    settings = [path for path in op.paths if p.AGENT_SETTINGS.search(path) or PROFILES.search(path)]
    if op.kind == "write" and settings and (p.GUARD_VARIABLE in op.text or "disableallhooks" in op.text):
        return deny("dev_switch" if p.GUARD_VARIABLE in op.text else "agent_settings")
    if any(p.REVIEWED.search(t) for t in targets):
        return deny("reviewed")
    if writes and any(p.SHARED.search(t) for t in targets):
        return deny("shared")
    if writes:
        # The repository's own hook settings are development files; any other agent settings are not.
        named = op.paths if not shell else tuple(
            absolute(token.strip("'\""), op.paths[0]) for token in TOKEN.findall(op.text) if p.AGENT_SETTINGS.search(token))
        if any(p.AGENT_SETTINGS.search(path) and path not in REPO_HOOKS for path in named):
            return deny("agent_settings")
    for name, args in found:
        command = human_command(name, args)
        if command:
            return deny(None, HUMAN.format(command))
    if op.kind == "search":
        roots = [re.split(r"[*?\[{]", path, maxsplit=1)[0].rstrip("/") or "/" for path in op.paths]
        if any(contains(root, directory) for root in roots for directory in SENSITIVE_DIRS):
            return deny("search_root")
    if shell and "googleapis.com" in op.text and any(name in NETWORK or PYTHON.fullmatch(name) for name, _ in found):
        return deny("network")
    if any(_has_hardlinks(path) for path in op.local_paths):
        return deny("hardlink")
    if developing:
        return None

    # Normal use only: the hook itself, the source code, and modules that reach Google or approvals.
    if any(p.HOOK.search(t) for t in targets):
        return deny("hook")
    if writes and any(p.SOURCE.search(t) for t in targets):
        return deny("source")
    # Python code: run by this command line, or written to a .py file to be run later.
    runs_python = any(PYTHON.fullmatch(name) or name.startswith("python -m ") for name, _ in found)
    python_input = runs_python or (op.kind == "write" and any(path.endswith(".py") for path in op.paths))
    if python_input and GSPREAD_LOGIN.search(op.text):
        return deny("credentials")
    # The module itself, also when written without a space (python -mspsheet_get.structure).
    modules = " ".join("import " + name.removeprefix("python -m ") for name, _ in found if name.startswith("python -m "))
    if python_input and (direct_code(op.text) or direct_code(modules)):
        return deny("direct")
    return None


def inspect_event(event):
    try:
        return decide(read_event(event), p.developing())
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
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}))


if __name__ == "__main__":
    main()
