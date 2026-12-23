"""Syntax adapters for PreToolUse. Never run user code or open named targets."""

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path


class ParseError(ValueError):
    pass


class ParserUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Command:
    words: tuple[str, ...]
    stdin: str | None = None
    # Parameter names are strings. Each value group occupies one positional slot.
    ps_args: tuple[str | tuple[str, ...], ...] | None = None
    # Bash prefix assignments (FOO=bar cmd): they apply only to this command.
    env: tuple[str, ...] = ()


def _env_assignment_values(source):
    """Literal values of $env:NAME = value and SetEnvironmentVariable calls.

    The PowerShell parser records only the left side of an assignment, so the
    value a later command would see (for example PYTHONPATH) is read from the
    literal assignment text here. Nothing is evaluated.
    """
    values = {}
    quoted = r"(?:'([^']*)'|\"([^\"]*)\"|([^\s;|&]+))"
    for name, single, double, bare in re.findall(r"\$env:([A-Za-z_]\w*)\s*=\s*" + quoted, source, re.IGNORECASE):
        values[name.casefold()] = next(v for v in (single, double, bare) if v is not None)
    for name, single, double, bare in re.findall(
        r"SetEnvironmentVariable\(\s*(?:'|\")([A-Za-z_]\w*)(?:'|\")\s*,\s*" + quoted, source, re.IGNORECASE
    ):
        values[name.casefold()] = next(v for v in (single, double, bare) if v is not None)
    return values


def powershell(source):
    env_values = _env_assignment_values(source)
    try:
        result = subprocess.run(
            [
                "pwsh",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(Path(__file__).with_name("guard_parser.ps1")),
            ],
            input=source.encode(),
            capture_output=True,
            timeout=8,
        )
    except FileNotFoundError:
        raise ParserUnavailable("PowerShell構文解析器（pwsh）を起動できません") from None
    except subprocess.TimeoutExpired:
        raise ParserUnavailable("PowerShell構文解析器（pwsh）が時間切れになりました") from None
    except OSError:
        raise ParserUnavailable("PowerShell構文解析器（pwsh）の起動に失敗しました") from None
    if result.returncode == 2:
        line, column = map(int, result.stdout.split())
        raise ParseError(f"PowerShell（{line}行{column}列）")
    if result.returncode != 0:
        raise ParserUnavailable("PowerShell構文解析器（pwsh）が異常終了しました")
    for entry in json.loads(result.stdout):
        if "words" in entry:
            parts = entry["words"]
            words = tuple(p if isinstance(p, str) else p["text"] for p in parts)
            args = []
            for part in parts[1:]:
                if isinstance(part, str):
                    args.append((part,))
                elif "values" in part:
                    args.append(tuple(part["values"]))
                else:
                    args.append("-" + part["parameter"] + (":" if "argument" in part else ""))
                    if "argument" in part:
                        args.append((part["argument"],))
            yield Command(words, entry.get("stdin"), tuple(args))
        else:
            key, value = next(iter(entry.items()))
            if key == "assignment":
                name = value.lstrip("$").casefold().removeprefix("env:").strip("\\/")
                if (found := env_values.get(name)) is not None:
                    value = f"{value}={found}"
            yield Command((":" + key, value))


def bash(source):
    return _shell_tree(source, "Bash")


def zsh(source):
    return _shell_tree(source, "zsh")


def _shell_tree(source, name):
    try:
        from tree_sitter import Language, Parser

        if name == "Bash":
            import tree_sitter_bash as grammar
        else:
            import tree_sitter_zsh as grammar
        parser = Parser(Language(grammar.language()))
    except ImportError, OSError, ValueError, TypeError:
        raise ParserUnavailable(
            f"{name}構文解析器を読み込めません．仮想環境の依存関係と読み取り権限を確認してください"
        ) from None
    root = parser.parse(source.encode()).root_node
    if root.has_error:
        raise ParseError(name)
    return _tree_commands(root)


def _tree_commands(root):

    def literal(node):
        if node.type == "concatenation":
            return "".join(map(literal, node.named_children))
        text = node.text.decode()
        if node.type in {"string", "raw_string"}:
            return text[1:-1].replace('\\"', '"') if node.type == "string" else text[1:-1]
        return text

    def assignment_text(node):
        name_node = node.child_by_field_name("name")
        value_node = node.child_by_field_name("value")
        name = literal(name_node) if name_node else ""
        return f"{name}={literal(value_node)}" if value_node else name

    # Prefix assignments of a command are attached to it (Command.env) instead
    # of being yielded after it, so they apply only to that command.
    prefixed: set[int] = set()
    todo = [root]
    while todo:
        node = todo.pop()
        if id(node) in prefixed:
            continue
        todo.extend(reversed(node.named_children))
        if node.type == "command":
            name = node.child_by_field_name("name")
            args = node.children_by_field_name("argument")
            assignments = []
            for child in node.named_children:
                if child.type == "variable_assignment":
                    assignments.append(assignment_text(child))
                    prefixed.add(id(child))
                    prefixed.update(id(sub) for sub in child.named_children)
            body = None
            if node.parent.type == "redirected_statement":
                for redirect in node.parent.named_children:
                    if redirect.type == "heredoc_redirect":
                        body = next((literal(n) for n in redirect.named_children if n.type == "heredoc_body"), "")
            yield Command((literal(name.named_children[0]), *map(literal, args)), body, None, tuple(assignments))
        elif node.type == "file_redirect":
            target = node.child_by_field_name("destination")
            if target and not target.text.isdigit():
                yield Command(
                    (
                        ":output" if b">" in node.text[: target.start_byte - node.start_byte] else ":input",
                        literal(target),
                    )
                )
        elif node.type == "variable_assignment":
            yield Command((":assignment", assignment_text(node)))
        elif node.type in {"variable_name", "simple_variable_name"}:
            yield Command((":variable", literal(node)))
        elif node.type in {"declaration_command", "unset_command"}:
            yield Command(tuple(literal(child) for child in node.children))


# Fish has different quoting and expansion rules. Accept literal words only.
_LITERAL = re.compile(r"""[\w./:@%,+=-]+|'[^'\\]*'|"[^"$!\\\x60]*" """, re.X)
_OPERATOR = re.compile(r"&&|\|\||\||;|\n|[012]?(?:>>?|<)")
_UNSUPPORTED = frozenset(
    "if then else elif fi while until for do done case esac repeat select function "
    "begin end switch eval source . alias builtin emulate setopt unsetopt set coproc "
    "foreach nocorrect noglob always try catch".split()
)


def fish(source):
    """Unsupported constructs are not syntax errors."""
    words, env, redirects = [], [], []
    pending = None
    pos = 0
    while pos < len(source):
        if source[pos] in " \t":
            pos += 1
            continue
        if op := _OPERATOR.match(source, pos):
            if pending:
                raise ValueError("unsupported shell syntax")
            pos = op.end()
            token = op[0]
            if token.endswith((">", "<")):
                pending = ":output" if token.endswith(">") else ":input"
                continue
            if token not in {";", "\n"} and not words:
                raise ParseError("fish")
            if words or env or redirects:
                yield from _fish_command(words, env, redirects)
                words, env, redirects = [], [], []
            continue
        parts = []
        while part := _LITERAL.match(source, pos):
            value = part[0]
            parts.append(value[1:-1] if value[0] in {"'", '"'} else value)
            pos = part.end()
        if not parts or (pos < len(source) and source[pos] not in " \t\n;|&<>"):
            raise ValueError("unsupported shell syntax")
        word = "".join(parts)
        if pending:
            redirects.append(Command((pending, word)))
            pending = None
        elif not words and re.match(r"[a-zA-Z_]\w*=", word):
            env.append(word)
        else:
            words.append(word)
    if pending:
        raise ParseError("fish")
    if words or env or redirects:
        yield from _fish_command(words, env, redirects)


def _fish_command(words, env, redirects):
    while words and words[0] in {"and", "or", "not"}:
        words.pop(0)
    if not words or not words[0] or words[0] in _UNSUPPORTED or words[0].startswith(("=", "-", ":")):
        raise ValueError("unsupported shell syntax")
    yield from redirects
    yield Command(tuple(words), env=tuple(env))


def shell_commands(shell, source):
    if shell in {"pwsh", "powershell"}:
        return powershell(source)
    if shell == "fish":
        return fish(source)
    if shell == "zsh":
        return zsh(source)
    if shell == "bash":
        return bash(source)
    raise ValueError("unsupported shell")


def inserted(value):
    if isinstance(value, list):
        for item in value:
            yield from inserted(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in {
                "content",
                "codecontent",
                "new_string",
                "newstring",
                "replace",
                "replacement",
                "replacementcontent",
            }:
                if isinstance(item, str):
                    yield item
            elif key.casefold() in {"edits", "replacementchunks"}:
                yield from inserted(item)


def patch_files(source):
    """Keep each file's additions separate from removed lines, context and other files."""
    target = None
    additions = []
    for line in source.splitlines():
        if line.startswith(("*** Add File:", "*** Update File:", "*** Delete File:", "*** Move to:")):
            if target:
                yield target, "\n".join(additions)
            target = line.partition(":")[2].strip()
            if not target:
                raise ValueError("missing patch target")
            additions = []
        elif line.startswith("+") and target:
            additions.append(line[1:])
        elif line.startswith("*** ") and line not in {"*** Begin Patch", "*** End Patch", "*** End of File"}:
            raise ParseError
    if not target:
        raise ParseError
    yield target, "\n".join(additions)


IMPORT = re.compile(r"^[ \t]*((?:from[ \t]+[\w.]+[ \t]+)?import\b(?:[ \t]*\([^)]*\)|[^\n]*))", re.M)


def import_statements(source):
    """The imports of a fragment that does not parse as a whole, such as an edit starting inside a block."""
    import ast

    found = []
    for match in IMPORT.finditer(source):
        try:
            ast.parse(match[1])
        except SyntaxError:
            continue
        found.append(match[1])
    return "\n".join(found)


def python_facts(source):
    """Return imported/used names, literal file operands, network call arguments, command lines and
    the names of environment variables, "*" when all their values are shown.

    A file operand is (path, writes). writes is None for a path whose contents are enumerated.
    """
    import ast
    import textwrap

    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError as exc:
        raise ParseError(f"Python（{exc.lineno}行{exc.offset}列）") from exc

    def string(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value

    def literal_path(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            left, right = literal_path(node.left), literal_path(node.right)
            if left is None or right is None:
                return None
            return left + right if isinstance(node.op, ast.Add) else str(Path(left) / right)
        if isinstance(node, ast.Call):
            name = resolve(dotted(node.func))
            if name in {"Path.home", "pathlib.Path.home"} and not node.args:
                return "~"
            if name in {"Path", "pathlib.Path", "os.path.join", "posixpath.join", "ntpath.join"} and node.args:
                parts = [literal_path(arg) for arg in node.args]
                if None not in parts:
                    return str(Path(*parts))
            if name in {"os.path.expanduser", "os.fspath", "str"} and len(node.args) == 1:
                return literal_path(node.args[0])
            if isinstance(node.func, ast.Attribute):
                base = literal_path(node.func.value)
                if base is not None:
                    if node.func.attr == "expanduser" and not node.args:
                        return base
                    if node.func.attr == "joinpath" and node.args:
                        parts = [literal_path(arg) for arg in node.args]
                        if None not in parts:
                            return str(Path(base, *parts))
            return None
        if isinstance(node, ast.JoinedStr):  # an unknown part stands as a name of its own
            return "".join(string(part) or "_" for part in node.values)
        return string(node)

    def dotted(node):
        parts = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""

    # Local import bindings: `import runpy as rp` binds rp, and
    # `from runpy import run_path as rp` binds rp to runpy.run_path. Call
    # names are resolved through the first component only; no flow analysis.
    bindings: dict[str, str] = {}

    def resolve(name):
        if not name:
            return ""
        head, sep, tail = name.partition(".")
        full = bindings.get(head)
        return full + sep + tail if full and sep else (full or name)

    def argv(node):
        """A literal command line: a list of strings, or one string split like a shell would."""
        import shlex

        if isinstance(node, (ast.List, ast.Tuple)):
            words = [string(item) for item in node.elts]
            return None if None in words else words
        if (line := string(node)) is not None:
            try:
                return shlex.split(line)
            except ValueError:
                return None
        return None

    modules, files, urls, launched, variables = set(), [], [], [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = alias.name
                else:
                    bindings.setdefault(alias.name.partition(".")[0], alias.name.partition(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                full = f"{node.module}.{alias.name}" if node.module else alias.name
                modules.add(full)
                bindings[alias.asname or alias.name] = full
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and resolve(dotted(node.value)) == "os.environ":
            variables.append(string(node.slice) or "")
        if isinstance(node, ast.Call):
            name = resolve(dotted(node.func))
            if name:
                modules.add(name)
            keywords = {kw.arg: kw.value for kw in node.keywords}
            first = node.args[0] if node.args else None
            if name in {"__import__", "importlib.__import__", "builtins.__import__", "importlib.import_module"}:
                if value := string(first or keywords.get("name")):
                    modules.add(value)
            elif name == "runpy.run_module":
                if value := string(first or keywords.get("mod_name")):
                    modules.add(value)
            elif name == "runpy.run_path":
                if path := literal_path(first or keywords.get("path_name") or keywords.get("path")):
                    files.append((path, False))
            owner = node.func.value if isinstance(node.func, ast.Attribute) else None
            method = getattr(node.func, "attr", "")
            if name in PATH_CALLS:
                roles = PATH_CALLS[name]
                for i, (key, writes) in enumerate(roles):
                    if path := literal_path(node.args[i] if len(node.args) > i else keywords.get(key)):
                        files.append((path, writes))
            elif name == "os.open":
                if path := literal_path(first or keywords.get("path")):
                    flags = node.args[1] if len(node.args) > 1 else keywords.get("flags")
                    files.append((path, bool(flags and re.search(r"O_(?:WRONLY|RDWR|CREAT)", ast.unparse(flags)))))
            elif name in {"os.getenv", "os.putenv", "os.unsetenv"} or name.startswith("os.environ."):
                every = name in {"os.environ.items", "os.environ.values"}
                variables.append("*" if every else string(first or keywords.get("key")) or "")
            elif name in {"print", "pprint.pprint", "json.dumps"}:
                shown = first.args[0] if isinstance(first, ast.Call) and first.args else first
                if resolve(dotted(shown)) == "os.environ":
                    variables.append("*")
            elif name in OPENERS:
                path = literal_path(first or keywords.get("file"))
                mode = node.args[1] if len(node.args) > 1 else keywords.get("mode")
                if path:
                    files.append((path, bool(set(string(mode) or "") & set("wax+"))))
            elif name in {"os.listdir", "os.scandir", "os.walk", "os.fwalk"}:
                if path := literal_path(first or keywords.get("path") or keywords.get("top")):
                    files.append((path, None))
            elif name in {"glob.glob", "glob.iglob"}:
                if path := literal_path(first or keywords.get("pathname")):
                    root = literal_path(keywords.get("root_dir"))
                    files.append((str(Path(root, path)) if root else path, None))
            # Path(...) and a / b are path objects. a + b is a str, whose methods touch no file.
            elif (isinstance(owner, ast.Call) or isinstance(owner, ast.BinOp) and isinstance(owner.op, ast.Div)) and (
                path := literal_path(owner)
            ):
                # str.replace takes two arguments, Path.replace one.
                moving = method in {"rename", "replace"} and len(node.args) + len(node.keywords) == 1
                if method == "open":
                    mode = string(first or keywords.get("mode")) or "r"
                    files.append((path, bool(set(mode) & set("wax+"))))
                elif method in {"read_text", "read_bytes", "stat", "exists", "is_file", "is_dir"}:
                    files.append((path, False))
                elif method in {"iterdir", "walk"}:
                    files.append((path, None))
                elif method in {"glob", "rglob"}:
                    if pattern := literal_path(first or keywords.get("pattern")):
                        path = str(Path(path, "**" if method == "rglob" else "", pattern))
                    files.append((path, None))
                elif method in {"write_text", "write_bytes", "unlink", "touch", "mkdir"} or moving:
                    files.append((path, True))
                    if moving and (dest := literal_path(first or keywords.get("target"))):
                        files.append((dest, True))
            # requests.Session().get reaches the same library as requests.get.
            client = resolve(dotted(owner.func if isinstance(owner, ast.Call) else owner))
            if name in {"urlopen", "urllib.request.urlopen", "urllib.request.Request"} or (
                (client.partition(".")[0] in {"requests", "httpx"} or client in {"session", "client"})
                and method in {"get", "post", "put", "patch", "delete", "request"}
            ):
                url = node.args[1] if method == "request" and len(node.args) > 1 else first
                if value := string(url or keywords.get("url")):
                    urls.append(value)
            if name in LAUNCHERS and (words := argv(first or keywords.get("args") or keywords.get("cmd"))):
                launched.append(words)
    return modules, files, urls, launched, variables


OPENERS = {"open", "io.open", "builtins.open", "codecs.open", "io.FileIO", "zipfile.ZipFile"} | {
    f"{name}.open" for name in ("gzip", "bz2", "lzma", "tarfile")
}
# Calls that change files by path: the keyword and whether it is written, for each leading argument.
PATH_CALLS = (
    {f"os.{name}": (("path", True),) for name in ("remove", "unlink", "rmdir", "mkdir", "truncate")}
    | {f"os.{name}": (("name", True),) for name in ("makedirs", "removedirs")}
    | {f"os.{name}": (("src", True), ("dst", True)) for name in ("rename", "replace")}
    | {f"os.{name}": (("src", False), ("dst", True)) for name in ("link", "symlink")}
    | {f"shutil.{name}": (("src", False), ("dst", True)) for name in ("copy", "copy2", "copyfile", "copytree")}
    | {"shutil.move": (("src", True), ("dst", True)), "shutil.rmtree": (("path", True),)}
    | {"sqlite3.connect": (("database", True),)}
)
LAUNCHERS = {
    f"subprocess.{name}"
    for name in ("run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput")
} | {"os.system", "os.popen"}
