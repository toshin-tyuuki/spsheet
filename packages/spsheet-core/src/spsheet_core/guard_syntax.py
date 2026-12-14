"""Syntax adapters for PreToolUse. Never run user code or open named targets."""
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess


class ParseError(ValueError):
    pass


@dataclass(frozen=True)
class Command:
    words: tuple[str, ...]
    stdin: str | None = None


def powershell(source):
    result = subprocess.run(
        ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File",
         str(Path(__file__).with_name("guard_parser.ps1"))],
        input=source.encode(), capture_output=True, timeout=8)
    if result.returncode == 2:
        raise ParseError
    result.check_returncode()
    for entry in json.loads(result.stdout):
        if "words" in entry:
            yield Command(tuple(entry["words"]), entry.get("stdin"))
        else:
            key, value = next(iter(entry.items()))
            yield Command((":" + key, value))


def bash(source):
    from tree_sitter import Language, Parser
    import tree_sitter_bash

    root = Parser(Language(tree_sitter_bash.language())).parse(source.encode()).root_node
    if root.has_error:
        raise ParseError

    def literal(node):
        if node.type == "concatenation":
            return "".join(map(literal, node.named_children))
        text = node.text.decode()
        if node.type in {"string", "raw_string"}:
            return text[1:-1].replace('\\"', '"') if node.type == "string" else text[1:-1]
        return text

    todo = [root]
    while todo:
        node = todo.pop()
        todo.extend(reversed(node.named_children))
        if node.type == "command":
            name = node.child_by_field_name("name")
            args = node.children_by_field_name("argument")
            body = None
            if node.parent.type == "redirected_statement":
                for redirect in node.parent.named_children:
                    if redirect.type == "heredoc_redirect":
                        body = next((literal(n) for n in redirect.named_children if n.type == "heredoc_body"), "")
            yield Command((literal(name.named_children[0]), *map(literal, args)), body)
        elif node.type == "file_redirect":
            target = node.child_by_field_name("destination")
            if target and not target.text.isdigit():
                yield Command((":output" if b">" in node.text[:target.start_byte-node.start_byte] else ":input",
                               literal(target)))
        elif node.type == "variable_assignment":
            yield Command((":assignment", literal(node.child_by_field_name("name"))))
        elif node.type == "variable_name":
            yield Command((":variable", literal(node)))
        elif node.type in {"declaration_command", "unset_command"}:
            yield Command(tuple(literal(child) for child in node.children))


def inserted(value):
    if isinstance(value, list):
        for item in value:
            yield from inserted(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key.casefold() in {"content", "codecontent", "new_string", "replacement", "replacementcontent"}:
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


def python_facts(source):
    """Return imported/used names, literal file operands and network call arguments."""
    import ast
    import textwrap
    try:
        tree = ast.parse(textwrap.dedent(source))
    except SyntaxError as exc:
        raise ParseError from exc
    def string(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value

    modules, files, urls = set(), [], []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Attribute):
            parts = []
            while isinstance(node, ast.Attribute):
                parts.append(node.attr)
                node = node.value
            if isinstance(node, ast.Name):
                modules.add(".".join([node.id, *reversed(parts)]))
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            keywords = {kw.arg: kw.value for kw in node.keywords}
            first = node.args[0] if node.args else None
            owner = getattr(node.func, "value", None)
            if name in {"open", "Path", "expanduser"}:
                path = string(first or keywords.get("file"))
                mode = string(node.args[1] if len(node.args) > 1 else keywords.get("mode"))
                if path:
                    files.append((path, name == "open" and bool(set(mode or "") & set("wax+"))))
            if isinstance(owner, ast.Call) and owner.args and getattr(owner.func, "id", "") == "Path":
                path = string(owner.args[0])
                if path and name in {"write_text", "write_bytes", "unlink", "touch", "mkdir"}:
                    files.append((path, True))
            if name in {"urlopen", "Request"} or (
                    getattr(owner, "id", "") in {"requests", "httpx", "session", "client"}
                    and name in {"get", "post", "put", "patch", "delete", "request"}):
                url = node.args[1] if name == "request" and len(node.args) > 1 else first
                if value := string(url or keywords.get("url")):
                    urls.append(value)
    return modules, files, urls
