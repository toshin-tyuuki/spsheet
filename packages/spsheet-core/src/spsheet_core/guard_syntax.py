"""Syntax adapters for PreToolUse. Never run user code or open named targets."""

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Nodes whose last command takes the redirects written after them.
COMMAND_LISTS = {"list", "pipeline", "negated_command"}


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


def _printed(name, args):
    """The text that echo or printf writes, when its arguments are literal."""

    def unescaped(text):
        return re.sub(r"\\([nt\\])", lambda m: {"n": "\n", "t": "\t", "\\": "\\"}[m[1]], text)

    if name == "echo":
        options = [arg for arg in args if re.fullmatch(r"-[neE]+", arg)]
        text = " ".join(arg for arg in args if not arg.startswith("-"))
        return unescaped(text) if any("e" in option for option in options) else text
    form, *values = args[1:] if args[:1] == ["--"] else args or [""]
    conversion = re.compile(r"%(?:%|[-#0 +]*[\d.]*[a-zA-Z])")
    slots = sum(found != "%%" for found in conversion.findall(form))
    # printf repeats its format until every value is used.
    rounds = -(-len(values) // slots) if slots and values else 1
    left = iter(values)
    return "".join(
        conversion.sub(lambda m: "%" if m[0] == "%%" else next(left, ""), unescaped(form)) for _ in range(rounds)
    )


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
    return _tree_commands(root, name)


def _tree_commands(root, shell):
    # Variables holding literal text at this point of the source, in reading order.
    values: dict[str, str] = {}

    def literal(node):
        if node.type == "concatenation":
            return "".join(map(literal, node.named_children))
        text = node.text.decode()
        if node.type == "raw_string":
            return text[1:-1]
        if node.type == "string":
            text = text[1:-1].replace('\\"', '"')
        return re.sub(r"(?<!\\)\$(?:(\w+)|\{(\w+)\})", lambda m: values.get(m[1] or m[2], m[0]), text)

    def expanded(text):
        """Commands in text that is expanded without treating its quotes as syntax."""
        return _shell_tree(f"cat <<EOF\n{text}\nEOF\n", shell)

    def redirection(node):
        """The operator, the path and the following words, which the grammar also reads as targets."""
        target, *others = node.children_by_field_name("destination") or [None]
        if target is None:
            return b"", None, []
        operator = node.text[: target.start_byte - node.start_byte]
        path = literal(target)
        # The zsh grammar reads the "!" of the operator >&! as part of the target.
        if shell == "zsh" and operator.endswith(b">&") and target.text.startswith(b"!"):
            path = path[1:] or (literal(others.pop(0)) if others else path)
        return operator, path, others

    def redirected(node):
        """The statement whose redirects apply to a command, if any.

        The grammar attaches a redirect after "a && b" or "a | b" to the whole list, not to b.
        """
        while (parent := node.parent) is not None:
            if parent.type == "redirected_statement":
                return parent if node == parent.child_by_field_name("body") else None
            if parent.type not in COMMAND_LISTS or node != parent.named_children[-1]:
                return None
            node = parent
        return None

    def command_words(node):
        name = node.child_by_field_name("name").named_children[0]
        args = node.children_by_field_name("argument")
        words = [command_word(name)]
        if name.type in {"simple_expansion", "expansion", "variable_ref"}:
            words = words[0].split()
        dash, later = [], []
        parent = redirected(node)
        if parent is not None:
            after = [child for child in parent.named_children if child.start_byte >= node.end_byte]
            # The Bash grammar leaves out a "-" just before a heredoc.
            end = after[0].start_byte if after else node.end_byte
            gap = parent.text[node.end_byte - parent.start_byte : end - parent.start_byte]
            dash = ["-"] if gap.strip() == b"-" else []
            for child in after:
                if child.type == "file_redirect":
                    later += redirection(child)[2]
                elif child.type == "heredoc_redirect":
                    later += child.children_by_field_name("argument")
        return [*words, *map(command_word, args), *dash, *map(command_word, later)]

    def given(node):
        """Literal text a command, or a command with redirects, takes from a heredoc or a here-string."""
        for child in node.named_children:
            if child.type == "heredoc_redirect":
                return next((n.text.decode() for n in child.named_children if n.type == "heredoc_body"), "")
            if child.type == "herestring_redirect":
                return literal(child.named_children[-1])

    def stdin(node):
        statement = redirected(node)
        if statement is not None and (text := given(statement)) is not None or (text := given(node)) is not None:
            return text
        whole, pipe = node, node.parent
        # The first command of a nested list takes the input of the whole list.
        while pipe is not None and (
            pipe == statement
            or pipe.type in COMMAND_LISTS
            and whole == pipe.named_children[0]
            and pipe.parent.type != "heredoc_redirect"
        ):
            whole, pipe = pipe, pipe.parent
        if pipe is None or pipe.type != "pipeline":
            return None
        before = [child for child in pipe.named_children if child.end_byte <= whole.start_byte]
        # The grammar puts the rest of the line "cat <<EOF | python" inside the heredoc.
        source = before[-1] if before else pipe.parent.parent if pipe.parent.type == "heredoc_redirect" else None
        if source is None:
            return None
        writer = source.child_by_field_name("body") if source.type == "redirected_statement" else source
        while writer is not None and writer.type in COMMAND_LISTS:
            writer = writer.named_children[-1]
        if writer is None or writer.type != "command":
            return None
        name, *args = command_words(writer) or [""]
        if name == "cat":
            return given(source)
        return _printed(name, args) if name in {"echo", "printf"} else None

    def in_double_quotes(node):
        """Whether a quote is literal, and the text in it live: "${x:-'...'}"."""
        expansion = False
        while (node := node.parent) and node.type not in {"command_substitution", "process_substitution"}:
            expansion |= node.type == "expansion"
            if node.type == "string":
                return expansion
        return False

    def assign(name, value, known=True):
        if known and value is not None and value.type != "array" and not re.search(rb"\$\(|`", value.text):
            values[name.text.decode()] = literal(value)
        else:
            values.pop(name.text.decode(), None)

    def command_word(node):
        text = literal(node)
        # zsh replaces an unquoted =name with the path of that command.
        return text[1:] if shell == "zsh" and len(text) > 1 and node.text.startswith(b"=") else text

    def evaluated(node):
        """Commands in the quoted text that ${(e)...} expands once more."""
        todo = [node]
        while todo:
            child = todo.pop()
            if child.type in {"raw_string", "string", "word"}:
                text = literal(child)
                if "\\" in text:
                    raise ValueError("unsupported shell syntax")
                yield from expanded(text)
            else:
                todo.extend(child.named_children)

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
            assignments = []
            for child in node.named_children:
                if child.type == "variable_assignment":
                    assignments.append(assignment_text(child))
                    prefixed.add(id(child))
                    prefixed.update(id(sub) for sub in child.named_children)
            yield Command(tuple(command_words(node)), stdin(node), None, tuple(assignments))
        elif node.type == "file_redirect":
            operator, path, _ = redirection(node)
            if path and not path.isdigit():
                yield Command((":output" if b">" in operator else ":input", path))
        elif node.type == "raw_string" and in_double_quotes(node):
            yield from expanded(node.text.decode()[1:-1])
        elif node.type == "for_statement":
            assign(node.child_by_field_name("variable"), node.child_by_field_name("value"))
        elif node.type == "expansion" and any(
            child.type == "expansion_flags" and b"e" in child.text for child in node.children
        ):
            yield from evaluated(node)
        elif node.type == "variable_assignment":
            yield Command((":assignment", assignment_text(node)))
            appended = any(child.type == "+=" for child in node.children)
            assign(node.child_by_field_name("name"), node.child_by_field_name("value"), not appended)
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
    pending = stdin = None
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
                yield from _fish_command(words, env, redirects, stdin)
                piped = token == "|" and words and words[0] in {"echo", "printf"}
                stdin = _printed(words[0], words[1:]) if piped else None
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
        yield from _fish_command(words, env, redirects, stdin)


def _fish_command(words, env, redirects, stdin):
    while words and words[0] in {"and", "or", "not"}:
        words.pop(0)
    if not words or not words[0] or words[0] in _UNSUPPORTED or words[0].startswith(("=", "-", ":")):
        raise ValueError("unsupported shell syntax")
    yield from redirects
    yield Command(tuple(words), stdin, env=tuple(env))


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
    from collections import Counter

    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError as exc:
        raise ParseError(f"Python（{exc.lineno}行{exc.offset}列）") from exc

    # Names bound exactly once, with the expression they stand for.
    constants: dict[str, ast.AST] = {}

    def bind(target, value):
        if isinstance(target, ast.Name):
            constants[target.id] = value
        elif isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple) and len(target.elts) == len(value.elts):
            for pair in zip(target.elts, value.elts):
                bind(*pair)

    def through(name, read):
        """Read what a name stands for. The name is hidden meanwhile, as it may refer to itself."""
        value = constants.pop(name.id, None)
        if value is None:
            return None
        try:
            return read(value)
        finally:
            constants[name.id] = value

    def string(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return through(node, string) if isinstance(node, ast.Name) else None

    # In a path or a line that is partly known, "_" stands for each unknown part.
    def joined(nodes, join):
        parts = [literal_path(node) for node in nodes]
        return None if set(parts) <= {None} else join(*("_" if part is None else part for part in parts))

    def literal_path(node):
        if isinstance(node, ast.Name):
            return through(node, literal_path)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Mod) and (text := string(node.left)) is not None:
                return re.sub(r"%(?:\(\w+\))?[-#0 +]*[\d.*]*[a-zA-Z]", "_", text)
            if isinstance(node.op, (ast.Div, ast.Add)):
                add = isinstance(node.op, ast.Add)
                return joined((node.left, node.right), lambda a, b: a + b if add else str(Path(a) / b))
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            base = literal_path(node.value)
            return None if base is None else str(Path(base).parent)
        if isinstance(node, ast.Call):
            name = resolve(dotted(node.func))
            if name in {"Path.home", "pathlib.Path.home"} and not node.args:
                return "~"
            if name in {"Path.cwd", "pathlib.Path.cwd", "os.getcwd"}:
                return "."
            if name in {"Path", "pathlib.Path", "os.path.join", "posixpath.join", "ntpath.join"} and node.args:
                return joined(node.args, lambda *parts: str(Path(*parts)))
            if name in {"os.path.expanduser", "os.path.abspath", "os.fspath", "str"} and len(node.args) == 1:
                return literal_path(node.args[0])
            if isinstance(node.func, ast.Attribute):
                base = literal_path(node.func.value)
                if base is not None:
                    if node.func.attr in {"expanduser", "resolve", "absolute", "as_posix"}:
                        return base
                    if node.func.attr == "joinpath" and node.args:
                        return joined((node.func.value, *node.args), lambda *parts: str(Path(*parts)))
                    if node.func.attr == "format":
                        return re.sub(r"\{[^{}]*\}", "_", base)
            return None
        if isinstance(node, ast.JoinedStr):
            return joined(
                [part.value if isinstance(part, ast.FormattedValue) else part for part in node.values],
                lambda *parts: "".join(parts),
            )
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
        """A command line: a list of words whose first one is known, or one string for a shell."""
        if isinstance(node, ast.Name):
            return through(node, argv)
        if isinstance(node, (ast.List, ast.Tuple)):
            words = []
            for item in node.elts:
                if isinstance(item, ast.Starred):
                    more = argv(item.value)
                    words.extend(more if isinstance(more, list) else ["_"])
                    continue
                called = resolve(dotted(item.func)) if isinstance(item, ast.Call) else ""
                if resolve(dotted(item)) == "sys.executable":
                    word = "python"
                else:
                    word = literal_path(item.args[0] if called == "shutil.which" and item.args else item)
                words.append("_" if word is None else word)
            return words if words and words[0] != "_" else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and isinstance(left := argv(node.left), list):
            right = argv(node.right)
            return left + (right if isinstance(right, list) else ["_"])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "split":
            return literal_path(node.args[0] if resolve(dotted(node.func)) == "shlex.split" else node.func.value)
        return literal_path(node)

    def environment(node):
        """Whether a value is os.environ or a copy of it."""
        if isinstance(node, ast.Name) and node.id in constants:
            return through(node, environment)
        name = resolve(dotted(node.func if isinstance(node, ast.Call) else node))
        return name in {"os.environ", "os.environ.copy"} or (
            isinstance(node, ast.Call) and name == "dict" and bool(node.args) and environment(node.args[0])
        )

    def set_names(node):
        """Names of the variables that a mapping such as {**os.environ, "NAME": "1"} sets."""
        if isinstance(node, ast.Name):
            return through(node, set_names) or []
        names = []
        for part in ast.walk(node) if node else ():
            if isinstance(part, ast.Dict):
                names += [string(key) or "" for key in part.keys if key]
            elif isinstance(part, ast.Call):
                names += [kw.arg or "" for kw in part.keywords]
        return names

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
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value:
            bind(node.target, node.value)
        elif isinstance(node, ast.withitem) and node.optional_vars:
            bind(node.optional_vars, node.context_expr)
        elif isinstance(node, ast.For) and getattr(getattr(node.iter, "func", None), "attr", "") in {
            "glob",
            "rglob",
            "iterdir",
        }:
            bind(node.target, ast.BinOp(node.iter.func.value, ast.Div(), ast.Constant("_")))
    bound = Counter(
        node.arg if isinstance(node, ast.arg) else node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.arg) or isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    )
    constants = {name: value for name, value in constants.items() if bound[name] == 1}
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and environment(node.value):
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
            elif (
                isinstance(owner, (ast.Call, ast.Name, ast.Attribute))
                or isinstance(owner, ast.BinOp)
                and isinstance(owner.op, ast.Div)
            ) and (path := literal_path(owner)):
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
            client = constants.get(owner.id, owner) if isinstance(owner, ast.Name) else owner
            while isinstance(client, ast.Call) and client.args and resolve(dotted(client.func)) == "contextlib.closing":
                client = client.args[0]
            client = resolve(dotted(client.func if isinstance(client, ast.Call) else client))
            if name in {"urlopen", "urllib.request.urlopen", "urllib.request.Request"} or (
                (client.partition(".")[0] in {"requests", "httpx"} or {client, dotted(owner)} & {"session", "client"})
                and method in {"get", "post", "put", "patch", "delete", "request"}
            ):
                url = node.args[1] if method == "request" and len(node.args) > 1 else first
                if value := literal_path(url or keywords.get("url")):
                    urls.append(value)
            if name == "os.environ.update":
                variables += set_names(node) + set_names(first)
            if name in LAUNCHERS:
                variables += set_names(keywords.get("env"))
                line = first or keywords.get("args") or keywords.get("cmd")
                if name == "asyncio.create_subprocess_exec":
                    line = ast.List(node.args)
                if line := argv(line):
                    launched.append(line)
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
} | {"os.system", "os.popen", "asyncio.create_subprocess_exec", "asyncio.create_subprocess_shell"}


def launched_commands(line):
    """The commands of a line that python_facts found: a list of words, or a string for a shell."""
    if isinstance(line, list):
        return [Command(tuple(line))]
    try:
        return list(bash(line))
    except ParseError:  # perhaps the syntax of cmd
        import shlex

        try:
            return [Command(tuple(shlex.split(line)))]
        except ValueError:
            return []
