"""Changes to Apps Script sources, exported as private candidates for human incorporation.

The AI sees only the redacted copy in sources/. Each edit replaces text that occurs exactly once in a
shared file. The executor maps the edit back onto the original through the token map the redaction
produced, and refuses whatever it cannot place exactly:

- The shared copy must be the last release, the originals must be the bytes that release was made
  from, and redacting them again must give the shared text.
- An edit may replace whole hidden tokens, never part of one. Text the edit leaves alone keeps the
  original bytes, including every hidden value.
- A label in new text becomes the original value only when it stands for exactly one value that is
  not a credential and needs no escaping. Any other label or marker is refused.
- Existing HTML and appsscript.json are rebuilt by the redaction and have no token map: only new
  files of those kinds can be added.

The person sees the originals before and after, chooses the edits, and receives a private candidate.
Nothing here changes the originals or contacts Google.
"""
from bisect import bisect_right
from dataclasses import dataclass, replace
import difflib
import hashlib
import json
import os
import re
import secrets
import shutil

from spsheet_core import access, projects
from spsheet_get import cell_exports, execution, gas as share, gas_redact

from .changes import ReviewError, check, show
from .plan import label

EDITABLE = (".gs", ".js")
ADDABLE = (".gs", ".js", ".html")
MAX_EDITS = 200
STANDALONE = share.STANDALONE
MARKER = re.compile(r"〈[^〉\n]{0,80}〉|<spreadsheet-[0-9a-f]{6,}>|(?:シート|名前付き範囲)_[0-9a-f]{12,}")
TOKENS = re.compile(MARKER.pattern + r"|\w+|\s+|[^\w\s]")
UNSAFE = re.compile(r"[\\'\"`\n\r  ]|\$\{")
REVEALS = ("この候補を後で共有すると，伏せていた値やその伏せ方がAIに見える形で変わります．"
           "選択を見直すか，原本を直接編集してください．")


def _candidate_tree_digest(folder):
    digest = hashlib.sha256()
    files = sorted((path for path in folder.rglob("*") if path.is_file()),
                   key=lambda path: path.relative_to(folder).as_posix())
    for path in files:
        name = path.relative_to(folder).as_posix().encode("utf-8")
        body = path.read_bytes()
        digest.update(len(name).to_bytes(4, "big"))
        digest.update(name)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


@dataclass
class GasPlan:
    gas: str            # the shared folder under sources/: its label or the standalone folder
    purpose: str
    edits: list         # {"file", "old", "new"} replaces old; {"file", "new"} adds a file
    manifest: str = ""  # SHA-256 of the shared manifest.json the edits were written against

    def __post_init__(self):
        check(self.gas == STANDALONE or (isinstance(self.gas, str) and re.fullmatch(r"spreadsheet-[0-9a-f]{10}", self.gas)),
              "gas には共有先フォルダ名（sources/ の下の spreadsheet-… または独立型スクリプト）を指定してください．")
        check(label(self.purpose, 300), "purpose に目的を300文字以内で指定してください．")
        check(isinstance(self.manifest, str) and re.fullmatch(r"(?:[0-9a-f]{64})?", self.manifest))
        check(isinstance(self.edits, list) and 0 < len(self.edits) <= MAX_EDITS,
              f"edits に1～{MAX_EDITS}件の変更を指定してください．")
        self.edits = [dict(edit) if isinstance(edit, dict) else edit for edit in self.edits]
        added = set()
        for number, edit in enumerate(self.edits, 1):
            check(isinstance(edit, dict) and set(edit) in ({"file", "old", "new"}, {"file", "new"})
                  and all(isinstance(v, str) for v in edit.values()),
                  f"変更{number}：file・old・new（新規ファイルは file・new）を文字列で指定してください．")
            for field in ("old", "new"):
                if field in edit:
                    edit[field] = edit[field].replace("\r\n", "\n")
                    check("\r" not in edit[field], "裸のCRを含む変更案は使用できません．")
            name = edit["file"]
            try:
                parts = [projects.component(part) for part in name.split("/")]
            except ValueError:
                parts = []
            check(parts and len(parts) <= share.MAX_DEPTH and name != share.MANIFEST,
                  f"変更{number}：ファイル名を確認してください．")
            if "old" in edit:
                check(name.endswith(EDITABLE), f"変更{number}：既存のファイルで変更できるのは .gs と .js だけです．"
                      "HTMLとappsscript.jsonは人が直接編集してください．")
                check(edit["old"] and edit["old"] != edit["new"], f"変更{number}：old と new を確認してください．")
            else:
                check(name.endswith(ADDABLE) and name not in added and edit["new"].strip(),
                      f"変更{number}：追加できるのは内容のある .gs・.js・.html を各1件です．")
                added.add(name)
        share.validate_relative_names([edit["file"] for edit in self.edits])

    def save(self, path):
        data = show(vars(self)).encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)

    def summary(self):
        lines = [f"目的　{self.purpose}", f"共有元　sources/{self.gas}/releases/（照合済み世代）"]
        for number, edit in enumerate(self.edits, 1):
            lines.append(f"変更{number}　{edit['file']}（{'変更' if 'old' in edit else '新規'}）")
            lines += ["- " + line for line in edit.get("old", "").splitlines()]
            lines += ["+ " + line for line in edit["new"].splitlines()]
        return "\n".join(lines)


def _folder(project_root, name):
    project = projects.project(project_root.name)
    pseudonyms = cell_exports.project_pseudonyms(project)
    sid = share.spreadsheet_of(project, name, pseudonyms)
    return share.verified_contents(project, sid, pseudonyms)


def locate(plan, texts, names):
    """(file, start, end, new) for each edit, in the shared text's coordinates."""
    try:
        share.validate_relative_names(set(names) | {edit["file"] for edit in plan.edits})
    except ValueError as exc:
        raise ReviewError(str(exc)) from None
    spans, located = {}, []
    for number, edit in enumerate(plan.edits, 1):
        name = edit["file"]
        if "old" in edit:
            text = texts.get(name)
            check(text is not None, f"変更{number}：{name} は共有されていないため変更できません．")
            start = text.find(edit["old"])
            check(start >= 0 and text.find(edit["old"], start + 1) < 0,
                  f"変更{number}：old が {name} の中で一度だけ現れる文字列になっていません．前後の行を含めてください．")
            end = start + len(edit["old"])
            check(all(end <= s or e <= start for s, e in spans.get(name, ())),
                  f"変更{number}：同じ箇所を変更する別の変更と重なっています．")
            spans.setdefault(name, []).append((start, end))
        else:
            check(name not in names and name not in spans and not any(n.startswith(name + "/") for n in names),
                  f"変更{number}：{name} は既にあります．")
            start = end = 0
        located.append((name, start, end, edit["new"]))
    return located


def with_base(project_root, plan):
    """Check a draft against the current shared copy and record which release it is written against."""
    try:
        _, raw, files = _folder(project_root, plan.gas)
        texts = {name: data.decode("utf-8") for name, data in files.items()}
    except (OSError, ValueError, KeyError, TypeError):
        raise ReviewError("共有済みのGASを読めません．gas のフォルダ名を確認し，管理者に公開履歴の照合を依頼してください．") from None
    locate(plan, texts, {item["name"] for item in json.loads(raw)["files"]})
    return replace(plan, manifest=hashlib.sha256(raw).hexdigest())


# --- executor ----------------------------------------------------------------------------------

class Script:
    """One original script and its shared form, with the boundaries of every token in both."""

    def __init__(self, result, original):
        self.text = result.text
        self.out, self.orig, self.verbatim = [0], [0], []
        for before, after in result.pieces:
            self.out.append(self.out[-1] + len(after))
            self.orig.append(self.orig[-1] + len(before))
            self.verbatim.append(before == after)
        if self.out[-1] != len(self.text) or self.orig[-1] != len(original):
            raise ReviewError("隠蔽結果と原本の対応を確認できません．")

    def position(self, offset):
        """The original offset for a shared offset, or None inside a hidden token."""
        i = bisect_right(self.out, offset) - 1
        if self.out[i] == offset:
            return self.orig[i]
        return self.orig[i] + offset - self.out[i] if self.verbatim[i] else None


@dataclass
class Edit:
    number: int
    file: str
    added: bool
    hunks: list            # (original start, original end, order key, original text, [(start, end, label)] restored)
    substitutions: list    # (label, original value)
    problem: str | None = None  # shown to the person only: whether a label can be restored depends on its value
    hidden_removed: int = 0     # hidden tokens the edit deletes, of which...
    secrets_removed: int = 0    # ...credentials


@dataclass(frozen=True)
class GasReviewVM:
    manifest: str
    selection: tuple[int, ...]
    files: tuple[tuple[str, bytes], ...]

    def lines(self, original):
        for name, data in self.files:
            before = original.get(name, b"")
            yield f"◆ {name}　{len(data):,} B"
            yield "  " + encoding_label(before) + " → " + encoding_label(data)
            old, new = (raw.decode("utf-8-sig").splitlines() for raw in (before, data))
            yield from difflib.unified_diff(old, new, fromfile=f"before/{name}",
                                            tofile=f"candidate/{name}", lineterm="")


def encoding_label(data):
    bom = "BOMあり" if data.startswith(b"\xef\xbb\xbf") else "BOMなし"
    ending = "CRLF" if b"\r\n" in data else "LF" if b"\n" in data else "改行なし"
    last = "末尾改行あり" if data.endswith(b"\n") else "末尾改行なし"
    return f"UTF-8 {bom}　{ending}　{last}"


class Change:
    """A verified proposal: where each edit goes in the originals, and the state it relies on."""

    def __init__(self, store, project_root, plan, pseudonyms):
        self.store, self.project, self.plan, self.pseudonyms = store, project_root, plan, pseudonyms
        try:
            self.sid = share.spreadsheet_of(project_root, plan.gas, pseudonyms)
        except (OSError, ValueError):
            raise ReviewError("共有元のスプレッドシートを特定できません．gas のフォルダ名を確認してください．") from None
        self.folder = share.ensure_folder(project_root, self.sid)
        self.source_id = cell_exports.gas_source_id(project_root, self.sid, self.folder)
        self.title = share._metadata(self.folder).get("title", "") if self.sid else STANDALONE
        manifest, self.files, self.raw = self.current()
        self.release_id = manifest["release_id"]
        self.disclosure = manifest["disclosure"]
        names = set(self.files) | {name for name, _ in self.skipped}
        context = gas_redact.Context(pseudonyms, self.disclosure, self.sid, execution._FullBooks(store))
        results = {r.name: r for r in gas_redact.process(self.files, context)}
        expected = {f["name"]: f.get("sha256") for f in manifest["files"]}
        found = {name: hashlib.sha256(r.text.encode()).hexdigest()
                 for name, r in results.items() if r.text is not None}
        check(found == expected, "共有時の隠蔽結果を再現できません．開示上限の変更のほか，共有後に構造を再取得して"
              "タブ名・名前付き範囲の仮名が変わった場合（タブの追加・改名など）にも起こります．"
              "人にGASの再共有を依頼し，最新の共有から変更案を作り直してください．")
        aliases = {}
        for result in results.values():
            for key, values in result.aliases.items():
                aliases.setdefault(key, set()).update(values)
        self.shared = {name: r.text for name, r in results.items() if r.text is not None}
        self.pieces = {name: r.pieces for name, r in results.items() if r.pieces is not None}
        located = locate(plan, self.shared, names)
        # Checks that do not depend on hidden values answer the AI at once. Anything that does is
        # shown to the person in the window: an immediate answer would let the AI probe the values.
        proposed = dict(self.shared)
        for name, start, end, new in sorted(located, key=lambda item: item[1], reverse=True):
            proposed[name] = proposed.get(name, "")[:start] + new + proposed.get(name, "")[end:]
        for name in {item[0] for item in located}:
            check(not name.endswith(EDITABLE) or not gas_redact.parse(proposed[name])[0].root_node.has_error,
                  f"変更後の {name} を解析できません．構文を確認してください．")
        self.edits = []
        for number, (name, start, end, new) in enumerate(located, 1):
            if start == end == 0 and name not in self.shared:
                edit = Edit(number, name, True, [], [])
                edit.hunks.append((0, 0, (0, 0), *self._restore(edit, new, aliases)))
            else:
                edit = self._map(number, Script(results[name], self.files[name]), name, start, end, new, aliases)
            self.edits.append(edit)

    def current(self):
        """(manifest, original texts, original bytes) after checking the release record and the originals."""
        try:
            shared, raw, _ = share.verified_contents(self.project, self.sid, self.pseudonyms, store=self.store)
            recorded = cell_exports.gas_originals(shared)
        except (OSError, ValueError):
            raise ReviewError("共有記録と照合できません．再公開せず管理者に公開履歴の照合を依頼してください．") from None
        check(hashlib.sha256(raw).hexdigest() == self.plan.manifest,
              "変更案の作成後にGASが再共有されています．最新の共有から変更案を作り直してください．")
        files, self.skipped, originals = share.read_sources(self.folder)
        check(recorded is not None and recorded == share.digests(originals),
              "共有後に原本が変更されたか，原本の記録がありません．人にGASの再共有を依頼してください．")
        return json.loads(raw), files, originals

    def _restore(self, edit, text, aliases):
        """The text with each label replaced by the one original value it stands for.

        Returns the text and where each restored value is in it. A label that stands for no value,
        several values, a credential, or a value that needs escaping stays as written and marks the
        edit as not applicable.
        """
        out, spans, pos = [], [], 0
        for match in MARKER.finditer(text):
            label = match.group(0)
            values = aliases.get(label, ())
            value = next(iter(values)) if len(values) == 1 else None
            if value is None or UNSAFE.search(value) or gas_redact.contains_secret(value):
                edit.problem = f"{label} は原本の値に置き換えられません．"
                value = label
            else:
                edit.substitutions.append((label, value))
            out.append(text[pos:match.start()])
            start = sum(map(len, out))
            spans.append((start, start + len(value), label))
            out.append(value)
            pos = match.end()
        out.append(text[pos:])
        return "".join(out), spans

    def _map(self, number, script, name, start, end, new, aliases):
        old = script.text[start:end]
        before, after = TOKENS.findall(old), TOKENS.findall(new)
        offsets = [start]
        for token in before:
            offsets.append(offsets[-1] + len(token))
        edit = Edit(number, name, False, [], [])
        matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            first, last = script.position(offsets[i1]), script.position(offsets[i2])
            check(first is not None and last is not None,
                  f"変更{number}：{name} の伏せ字・仮名の一部だけを変更しています．伏せた値はまとめて残すか置き換えてください．")
            for i, verbatim in enumerate(script.verbatim):
                if not verbatim and first <= script.orig[i] and script.orig[i + 1] <= last and script.orig[i] < last:
                    edit.hidden_removed += 1
                    edit.secrets_removed += gas_redact.SECRET in script.text[script.out[i]:script.out[i + 1]]
            edit.hunks.append((first, last, (offsets[i1], start), *self._restore(edit, "".join(after[j1:j2]), aliases)))
        return edit

    # --- results ---------------------------------------------------------------------------
    @staticmethod
    def _apply(text, hunks):
        """The new text, and for each hunk (new start, new end, original start, original end, restored spans)."""
        out, spans, pos, size = [], [], 0, 0
        # Edits meeting at one point keep the order they have in the shared text.
        for first, last, _, value, restored in sorted(hunks, key=lambda h: h[:3]):
            out += [text[pos:first], value]
            size += first - pos
            spans.append((size, size + len(value), first, last, [(size + s, size + e, label) for s, e, label in restored]))
            size += len(value)
            pos = last
        out.append(text[pos:])
        return "".join(out), spans

    def _keeps_hidden(self, name, pieces, spans):
        """Whether every token the AI saw hidden is hidden the same way, and restored values show only their labels.

        pieces are the new redaction's (original, shared) tokens. A token outside the edits must be
        the same token as before, and if it was hidden, hidden with the same text. A token in an edit
        is the AI's own text; one that holds a restored value must read exactly as the AI wrote it.
        """
        before, pos = {}, 0
        for original, shown in self.pieces.get(name, ()):
            if original:  # an empty gap carries nothing, and would hide the token at the same offset
                before[pos] = (original, shown)
            pos += len(original)
        pos = 0
        for original, shown in pieces:
            a, b = pos, pos + len(original)
            pos = b
            if not original:
                continue
            touched = [s for s in spans if (s[0] < b and a < s[1]) or (s[0] == s[1] and a < s[0] < b)]
            if not touched:
                shift = sum((end - start) - (last - first) for start, end, first, last, _ in spans if end <= a)
                old = before.get(a - shift)
                if old is None or old[0] != original or (old[0] != old[1] and old[1] != shown):
                    return False
                continue
            within = len(touched) == 1 and touched[0][0] <= a and b <= touched[0][1]
            restored = [r for s in touched for r in s[4] if r[0] < b and a < r[1]]
            if not restored:
                if not (within or original == shown):
                    return False
                continue
            if not within or any(r[0] < a or b < r[1] for r in restored):
                return False
            expected = original
            for start, end, label in sorted(restored, reverse=True):
                expected = expected[:start - a] + label + expected[end - a:]
            if shown != expected:
                return False
        return True

    def compose(self, selected):
        """Freeze the selected edits as the exact bytes the person will review.

        Refuses a selection that does not parse, or whose redaction would show the AI a value it
        has only seen hidden: a label put where text is kept, or a hidden constant given a new role.
        """
        by_file = {}
        self.composed = None
        check(selected and all(type(n) is int and 1 <= n <= len(self.edits) for n in selected),
              "候補に含める変更を確認してください．")
        selection = tuple(sorted(number - 1 for number in selected))
        for edit in self.edits:
            if edit.number in selected:
                check(edit.problem is None, f"変更{edit.number}：{edit.problem}")
                by_file.setdefault(edit.file, []).extend(edit.hunks)
        texts, layout = dict(self.files), {}
        for name, hunks in by_file.items():
            texts[name], layout[name] = self._apply(texts.get(name, ""), hunks)
        context = gas_redact.Context(self.pseudonyms, self.disclosure, self.sid, execution._FullBooks(self.store))
        results = gas_redact.process(texts, context)
        for result in results:
            if result.name not in by_file:
                # Redaction depends on how names are used in every file: unchanged files must read the same.
                check(result.text == self.shared.get(result.name), REVEALS)
                continue
            if result.text is None:
                raise ReviewError(f"変更後の {result.name} を解析できません．選択を見直してください．")
            if result.pieces is None:  # a new HTML file: no token map, so its text must be the AI's own
                check(not any(s[4] for s in layout[result.name]), REVEALS)
            else:
                check(self._keeps_hidden(result.name, result.pieces, layout[result.name]), REVEALS)
        if self.sid and self.disclosure == "full":
            context.reveals(self.sid)  # as share.prepare does, for the manifest
        files = tuple((name, self.encode(name, texts[name])) for name in sorted(by_file))
        self.composed = GasReviewVM(self.plan.manifest, selection, files)
        return self.composed

    def preview(self, edit):
        """A unified diff of the originals for one edit, for the person only."""
        before = self.files.get(edit.file, "")
        after, _ = self._apply(before, edit.hunks)
        lines = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=2)
        return [line for index, line in enumerate(lines) if index >= 2]

    def encode(self, name, text):
        data = self.raw.get(name)
        if data is None:
            return text.encode("utf-8")
        crlf = b"\r\n" in data
        check(not (crlf and re.search(rb"(?<!\r)\n", data)), f"{name} は改行コードが混在しているため変更できません．")
        body = (text.replace("\n", "\r\n") if crlf else text).encode("utf-8")
        return (b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b"") + body

    def candidate_artifact(self, changed, candidate_id):
        """Return the exact candidate tree bytes and a stable digest before any output is created."""
        self.current()  # the release and the originals are still those the person reviewed
        check(changed is self.composed and changed.manifest == self.plan.manifest,
              "候補が変わりました．最終差分を確認し直してください．")
        check(cell_exports.gas_source_id(self.project, self.sid, self.folder) == self.source_id,
              "原本の登録が変更されました．")
        data = dict(changed.files)
        manifest = {
            "format": "spsheet-gas-candidate-v1",
            "candidate_id": candidate_id,
            "project_id": cell_exports.gas_project_id(self.project),
            "source_id": self.source_id,
            "release_id": self.release_id,
            "base_manifest_sha256": self.plan.manifest,
            "selected_edit_ids": list(changed.selection),
            "original_sha256": {name: hashlib.sha256(self.raw[name]).hexdigest()
                                for name in sorted(data) if name in self.raw},
            "candidate_sha256": {name: hashlib.sha256(data[name]).hexdigest()
                                 for name in sorted(data)},
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        digest = hashlib.sha256()
        for name, body in sorted((*data.items(), ("manifest.json", manifest_bytes))):
            encoded = name.encode("utf-8")
            digest.update(len(encoded).to_bytes(4, "big"))
            digest.update(encoded)
            digest.update(len(body).to_bytes(8, "big"))
            digest.update(body)
        return data, manifest_bytes, digest.hexdigest()

    def export_candidate(self, changed, candidate_id=None, expected_digest=None, *, on_placed=None):
        """Write an immutable private candidate without modifying the source or published copy."""
        candidate_id = candidate_id or secrets.token_hex(16)
        check(re.fullmatch(r"[0-9a-f]{32}", candidate_id), "候補識別子を確認してください．")
        data, manifest_bytes, artifact_digest = self.candidate_artifact(changed, candidate_id)
        check(expected_digest is None or expected_digest == artifact_digest,
              "承認済み候補の内容が変わりました．")
        home = projects.direct(access.home())
        sources = projects.direct(home / "sources")
        private = projects.direct(share.private_root(self.project))
        root = projects.direct(private / "candidates")
        # Create each component separately: parents=True would apply the process umask to
        # intermediate directories and can leave a readable tree under umask 022.
        for folder in (home, sources, private, root):
            if not folder.exists():
                folder.mkdir(mode=0o700)
            if not share.verify_release_acl((folder,)):
                raise ReviewError("候補の非公開領域を安全に確認できません．")
        stage = projects.direct(root / f".stage-{candidate_id}")
        final = projects.direct(root / candidate_id)
        stage.mkdir(mode=0o700)
        if not share.verify_release_acl((home, sources, private, root, stage)):
            shutil.rmtree(stage, ignore_errors=True)
            raise ReviewError("候補の非公開領域を安全に確認できません．")
        try:
            for name, body in sorted(data.items()):
                target = share.private_parent(stage, name)
                with share.private_open(target) as out:
                    out.write(body)
                    out.flush()
                    os.fsync(out.fileno())
            with share.private_open(stage / "manifest.json") as out:
                out.write(manifest_bytes)
                out.flush()
                os.fsync(out.fileno())
            tree = tuple(stage.rglob("*"))
            if not share.verify_release_acl((home, sources, private, root, stage, *tree)):
                raise ReviewError("候補のファイル権限を安全に確認できません．")
            os.rename(stage, final)
            if on_placed:
                on_placed()
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        # A failure after rename is a possibly completed output. Keep it and leave the
        # durable intent unresolved for reconciliation; never retry into a second candidate.
        tree = tuple(final.rglob("*"))
        if (not share.verify_release_acl((home, sources, private, root, final, *tree))
                or _candidate_tree_digest(final) != artifact_digest):
            raise RuntimeError("候補は配置されましたが，内容または権限を照合できません．")
        return candidate_id

def diff_view(dialog, lines, ui):
    import tkinter as tk
    from tkinter import ttk

    tools = ttk.Frame(dialog, padding=(12, 4))
    tools.pack(fill="x")
    ttk.Label(tools, text="差分を検索").pack(side="left")
    query = tk.StringVar(dialog)
    entry = ttk.Entry(tools, textvariable=query, width=22)
    entry.pack(side="left", padx=6)
    changes_only = tk.BooleanVar(dialog)
    ttk.Checkbutton(tools, text="変更行のみ", variable=changes_only,
                    command=lambda: render(0)).pack(side="left")
    following = ttk.Button(tools, text="次へ", command=lambda: render(page + 1))
    following.pack(side="right")
    previous = ttk.Button(tools, text="前へ", command=lambda: render(page - 1))
    previous.pack(side="right")
    count = ttk.Label(tools)
    count.pack(side="right", padx=6)
    pane = ttk.Frame(dialog, padding=(12, 0))
    pane.pack(fill="both", expand=True)
    preview = tk.Text(pane, wrap="none", font="TkFixedFont", width=80, height=12,
                      padx=8, pady=6, relief="flat", background=ui.SUBTLE, foreground=ui.INK)
    ui.scroll_when_needed(preview)
    ui.scroll_when_needed(preview, "x")
    preview.pack(fill="both", expand=True)
    preview.tag_configure("+", background=ui.OK_BG, foreground=ui.OK_FG)
    preview.tag_configure("-", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
    preview.tag_configure("◆", foreground=ui.BLUE)
    page = 0
    pending = None

    def render(index):
        nonlocal page, pending
        if pending:
            dialog.after_cancel(pending)
            pending = None
        needle = query.get().casefold()
        only = changes_only.get()
        matches = []
        heading = ""
        for line in lines:
            if line.startswith("◆ "):
                heading = line
            if only and not line.startswith(("+", "-")):
                continue
            if not needle or needle in line.casefold() or needle in heading.casefold():
                matches.append((heading, line))
        last = max(0, (len(matches) - 1) // 100)
        page = max(0, min(index, last))
        previous.configure(state="normal" if page else "disabled")
        following.configure(state="normal" if page < last else "disabled")
        count.configure(text=f"{len(matches):,} 行　{page + 1}/{last + 1}")
        preview.configure(state="normal")
        preview.delete("1.0", "end")
        current = None
        for heading, line in matches[page * 100:page * 100 + 100]:
            if current != heading and line != heading:
                preview.insert("end", heading + "\n", "◆")
            current = heading
            preview.insert("end", line + "\n", line[:1] if line.startswith(("+", "-", "◆")) else ())
        preview.configure(state="disabled")
        preview.yview_moveto(0)

    def search(*_):
        nonlocal pending
        if pending:
            dialog.after_cancel(pending)
        pending = dialog.after(180, render, 0)

    query.trace_add("write", search)
    entry.bind("<Return>", lambda _: render(0))
    dialog.bind("<Control-f>", lambda _: entry.focus_set())
    render(0)
    entry.focus_set()


def review(change, on_export, on_failure=None):
    """The person reviews the final composed result and exports a private candidate.

    on_failure(): an unexpected error in the window, so that closing it is not recorded as declined.
    """
    import tkinter as tk
    from tkinter import ttk
    from spsheet_core import review_style as ui

    from spsheet_core.task_shell import TaskReviewShell
    shell = TaskReviewShell()
    root = shell.root
    root.title("GAS候補の作成  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 1080, 720, min_width=760, min_height=480)

    def failed(_type, exc, _traceback):
        access.record_error(exc)
        status.set("処理できませんでした．原本と配置フォルダを確認してください．")
        if on_failure:
            on_failure()

    root.report_callback_exception = failed
    frame = ttk.Frame(root, padding=(18, 14))
    frame.pack(fill="both", expand=True)

    footer = ttk.Frame(frame)
    footer.pack(side="bottom", fill="x", pady=(10, 0))
    status = tk.StringVar(root, value="候補に含める変更を選んでください．原本と共有済み内容は変更しません．")
    status_label = ttk.Label(frame, textvariable=status, wraplength=1000)
    status_label.pack(side="bottom", anchor="w", pady=(6, 0))
    ui.wrap_to(status_label, frame, 40)
    ui.divider(frame, side="bottom", pady=(8, 0))

    ttk.Label(frame, text="GAS変更候補を確認", style="Title.TLabel").pack(anchor="w")
    card = ttk.Frame(frame, style="Card.TFrame", padding=(12, 8))
    card.pack(fill="x", pady=(8, 8))
    target = f"{change.title or 'スプレッドシート'}（{change.sid}）" if change.sid else STANDALONE
    ttk.Label(card, text=f"案件　{change.project.name}　｜　対象　{target}", style="CardStrong.TLabel",
              wraplength=1000).pack(anchor="w")
    ttk.Label(card, text=f"提案の目的　{change.plan.purpose}", style="Card.TLabel", wraplength=1000).pack(anchor="w")
    ttk.Label(card, text="候補の保存先　実行側の非公開フォルダ．原本への取り込みと公開は別の操作です．",
              style="CardHint.TLabel", wraplength=1000).pack(anchor="w")
    for label in card.winfo_children():
        ui.wrap_to(label, card, 28)

    body = ttk.PanedWindow(frame, orient="horizontal")
    body.pack(fill="both", expand=True)
    choices = ui.ScrollableFrame(body)
    choices.canvas.configure(width=280)
    body.add(choices, weight=0)
    pane = ttk.Frame(body)
    details = tk.Text(pane, wrap="none", font="TkFixedFont", background=ui.SUBTLE, foreground=ui.INK,
                      relief="flat", padx=10, pady=8, highlightthickness=1, highlightbackground=ui.LINE)
    ui.scroll_when_needed(details)
    ui.scroll_when_needed(details, "x")
    details.pack(side="left", fill="both", expand=True)
    details.tag_configure("heading", font=("TkDefaultFont", 10, "bold"), foreground=ui.BLUE)
    details.tag_configure("add", background=ui.OK_BG, foreground=ui.OK_FG)
    details.tag_configure("remove", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
    details.tag_configure("note", foreground=ui.WARN_FG)
    body.add(pane, weight=1)

    selected = {}
    for edit in change.edits:
        details.mark_set(f"edit{edit.number}", "end-1c")
        details.mark_gravity(f"edit{edit.number}", "left")
        kind = "新規ファイル" if edit.added else "変更"
        details.insert("end", f"変更{edit.number}　{edit.file}（{kind}）\n", "heading")
        if edit.problem:
            details.insert("end", f"適用できません　{edit.problem}\n", "remove")
        if edit.hidden_removed:
            details.insert("end", f"共有時に伏せた値を {edit.hidden_removed} 箇所削除します"
                           + (f"（うち認証情報 {edit.secrets_removed} 箇所）" if edit.secrets_removed else "") + "\n",
                           "remove" if edit.secrets_removed else "note")
        for value_label, value in edit.substitutions:
            details.insert("end", f"仮名を原本の値に置換　{value_label} → {value}\n", "note")
        for line in change.preview(edit):
            details.insert("end", line + "\n", "add" if line.startswith("+") else "remove" if line.startswith("-") else ())
        details.insert("end", "\n")
        selected[edit.number] = tk.BooleanVar(root, value=not edit.problem)
        row = ttk.Frame(choices.inner)
        row.pack(fill="x", pady=2)
        ttk.Checkbutton(row, variable=selected[edit.number], command=lambda: refresh(),
                        state="disabled" if edit.problem else "normal").pack(side="left")
        ttk.Button(row, text=f"変更{edit.number}　{edit.file}（{'適用不可' if edit.problem else kind}）", style="Plain.TButton",
                   command=lambda n=edit.number: details.see(f"edit{n}")).pack(side="left", fill="x")
    details.configure(state="disabled")

    def chosen():
        return {number for number, var in selected.items() if var.get()}

    def refresh():
        change.composed = None
        count = len(chosen())
        apply_button.configure(state="normal" if count else "disabled", text=f"選択した変更を確認（{count} 件）")

    def submit():
        numbers = chosen()
        try:
            changed = change.compose(numbers)
        except ReviewError as exc:
            status.set(str(exc))
            return
        diff = tuple(changed.lines(change.raw))
        dialog = tk.Toplevel(root)
        dialog.title("GAS候補の最終差分を確認")
        dialog.transient(root)
        ui.fit_window(dialog, 920, 560, min_width=640, min_height=420)
        dialog.grab_set()
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        summary = ttk.Label(dialog, text=f"{len(numbers)} 件の変更，{len(changed.files)} ファイル．この内容を非公開の候補に出力します．",
                            wraplength=760)
        summary.pack(fill="x", padx=12, pady=10)
        ui.wrap_to(summary, dialog, 24)
        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(side="bottom", fill="x")
        diff_view(dialog, diff, ui)
        ttk.Button(buttons, text="戻る", command=dialog.destroy).pack(side="left")
        def export():
            try:
                status.set(on_export(changed, len(numbers)))
            except Exception as exc:
                access.record_error(exc)
                status.set("候補を出力できませんでした．原本と共有済み内容は変更していません．")
                if on_failure:
                    on_failure()
            dialog.destroy()
            apply_button.destroy()
            close.configure(text="閉じる")
            root.quit()
        ttk.Button(buttons, text="この差分を候補に出力", style="Primary.TButton", command=export).pack(side="right")

    close = ttk.Button(footer, text="今回は見送る", command=root.destroy)
    close.pack(side="left")
    apply_button = ttk.Button(footer, style="Primary.TButton", command=submit)
    apply_button.pack(side="right")
    refresh()
    root.bind("<Escape>", lambda _e: root.destroy())
    try:
        shell.wait()
    finally:
        shell.destroy()


def process(store, plan, project, *, retry=False):
    """Verify, review the final diff, export a private candidate and record the result."""
    from spsheet_core.outcome import Outcome
    if project is None:
        return Outcome("invalid", "GASの変更案は案件の changes/ に保存してください．")
    root = projects.project(project)
    pseudonyms = cell_exports.project_pseudonyms(root)
    try:
        sid = share.spreadsheet_of(root, plan.gas, pseudonyms)
    except (OSError, ValueError):
        return Outcome("invalid", "共有元を特定できません．")
    book = sid or STANDALONE
    digest = store.claim_retry(plan, book) if retry else store.claim(plan, book)
    if not digest:
        return Outcome("duplicate", "受付済み")
    attempt_id = store.attempt_for(digest)
    state = {"status": "declined", "candidate_id": None, "selected": 0}

    def allowed():
        return not sid or store.mode(sid, "gas_edit") != "禁止"

    def abort_candidate_intent():
        if store.abort_gas_candidate_intent(attempt_id, digest):
            return
        intent = store.gas_candidate_intent(attempt_id)
        row = store.attempt(attempt_id)
        if not intent or intent[3] != "ABORTED" or not row or row[6] != "REJECTED_NOT_APPLIED":
            raise RuntimeError("GAS候補のintentを未適用として確定できません．")

    def on_export(changed, selected_count):
        candidate_id = secrets.token_hex(16)
        intent_created = False
        try:
            check(selected_count == len(changed.selection), "選択件数が一致しません．")
            check(allowed(), "許可が変更されました．候補の出力を中止しました．")
            check(attempt_id is not None, "候補の試行識別子を確認できません．")
            check(store.update_attempt_selection(attempt_id, selected_count, len(plan.edits) - selected_count),
                  "試行の選択件数を確定できません．")
            check(store.transition_attempt(attempt_id, "REVIEW", "READY"), "試行状態を確認できません．")
            _, _, candidate_digest = change.candidate_artifact(changed, candidate_id)
            check(allowed(), "許可が変更されました．候補の出力を中止しました．")
            store.create_gas_candidate_intent(
                attempt_id, digest, candidate_id, candidate_digest, change.release_id,
                selected_count, len(plan.edits) - selected_count)
            intent_created = True
            change.export_candidate(changed, candidate_id, candidate_digest,
                                    on_placed=lambda: state.update(placed=True))
        except ReviewError as exc:
            if state.get("placed"):
                state.update(status="exported_unrecorded", candidate_id=candidate_id,
                             selected=selected_count, unselected=len(plan.edits) - selected_count)
                return "候補は配置されましたが，照合または履歴の確認に失敗しました．再出力せず履歴を確認してください．"
            state.update(status="rejected", message=str(exc))
            if intent_created:
                try:
                    abort_candidate_intent()
                except Exception as record_exc:
                    access.record_error(record_exc)
                    state.update(status="unknown", message="候補の出力状態を照合できません．再実行せず履歴を確認してください．")
            else:
                store.record(digest, "候補出力前に拒否")
                if attempt_id:
                    row = store.attempt(attempt_id)
                    if row and row[6] in ("REVIEW", "READY"):
                        store.transition_attempt(attempt_id, row[6], "REJECTED_NOT_APPLIED", effect="none")
            return f"候補を出力できませんでした．{exc}"
        except Exception as exc:
            access.record_error(exc)
            if state.get("placed"):
                state.update(status="exported_unrecorded", candidate_id=candidate_id,
                             selected=selected_count, unselected=len(plan.edits) - selected_count)
                return "候補は配置されましたが，照合または履歴の確認に失敗しました．再出力せず履歴を確認してください．"
            final = share.private_root(root) / "candidates" / candidate_id
            try:
                final.lstat()
            except FileNotFoundError:
                pass
            except OSError:
                state.update(status="unknown", message="候補の配置状態を確認できません．再出力せず履歴を確認してください．")
                return state["message"]
            else:
                try:
                    placed_matches = _candidate_tree_digest(final) == candidate_digest
                except Exception:
                    placed_matches = False
                if placed_matches:
                    state.update(status="exported_unrecorded", candidate_id=candidate_id,
                                 selected=selected_count, unselected=len(plan.edits) - selected_count)
                    return "候補は配置されましたが，照合または履歴の確認に失敗しました．再出力せず履歴を確認してください．"
                state.update(status="unknown", message="候補の配置状態を照合できません．再出力せず履歴を確認してください．")
                return state["message"]
            # If a commit failed after SQLite may have committed, consult the durable
            # intent before deciding whether the filesystem effect is safe to abort.
            intent = None
            try:
                intent = store.gas_candidate_intent(attempt_id) if attempt_id else None
            except Exception:
                pass
            if intent and intent[0] == candidate_id:
                try:
                    abort_candidate_intent()
                    state.update(status="rejected", message="候補を確定できませんでした．原本と共有済み内容は変更していません．")
                except Exception as record_exc:
                    access.record_error(record_exc)
                    state.update(status="unknown", message="候補の出力状態を照合できません．再実行せず履歴を確認してください．")
            else:
                state.update(status="rejected", message="候補を確定できませんでした．原本と共有済み内容は変更していません．")
                try:
                    store.record(digest, "候補出力前に停止")
                    row = store.attempt(attempt_id) if attempt_id else None
                    if row and row[6] in ("REVIEW", "READY"):
                        store.transition_attempt(attempt_id, row[6], "REJECTED_NOT_APPLIED", effect="none")
                except Exception:
                    state.update(status="unknown", message="試行履歴を確定できません．再実行せず履歴を確認してください．")
            return state["message"]
        state.update(status="gas_candidate_exported", candidate_id=candidate_id,
                     selected=selected_count, unselected=len(plan.edits) - selected_count)
        try:
            store.finish_gas_candidate_intent(attempt_id, digest)
        except Exception as exc:
            access.record_error(exc)
            state["status"] = "exported_unrecorded"
            return "候補を出力しましたが，履歴を確定できませんでした．再実行せず履歴を確認してください．"
        return f"非公開候補を出力しました（識別子 {candidate_id}）．原本への取り込みと公開は別操作です．"

    def on_failure():
        # Export callbacks record their own outcome; this covers errors before export begins.
        if state["status"] == "declined":
            state.update(status="rejected", message="候補出力前に停止しました．")
            store.record(digest, "候補出力前に停止")
            if attempt_id:
                store.transition_attempt(attempt_id, "REVIEW", "REJECTED_NOT_APPLIED", effect="none")

    try:
        if not allowed():
            store.record(digest, "禁止")
            if attempt_id:
                store.transition_attempt(attempt_id, "PREPARED", "REJECTED_NOT_APPLIED", effect="none")
            return Outcome("rejected", "GASの変更は許可されていません．")
        if attempt_id:
            check(store.transition_attempt(attempt_id, "PREPARED", "REVIEW"), "試行状態を確認できません．")
        change = Change(store, root, plan, pseudonyms)
        review(change, on_export, on_failure)
    except ReviewError as exc:
        store.record(digest, "候補出力前に拒否")
        if attempt_id:
            row = store.attempt(attempt_id)
            if row and row[6] in ("PREPARED", "REVIEW", "READY"):
                store.transition_attempt(attempt_id, row[6], "REJECTED_NOT_APPLIED", effect="none")
        return Outcome("rejected", f"候補出力前に停止しました．{exc}", attempt_id=attempt_id)
    except Exception as exc:
        if state["status"] not in ("declined", "rejected"):
            raise
        access.record_error(exc)
        store.record(digest, "候補出力前に停止")
        if attempt_id:
            row = store.attempt(attempt_id)
            if row and row[6] in ("PREPARED", "REVIEW", "READY"):
                store.transition_attempt(attempt_id, row[6], "REJECTED_NOT_APPLIED", effect="none")
        return Outcome("rejected", "候補出力前に停止しました．", attempt_id=attempt_id)
    if state["status"] == "declined":
        store.record(digest, "見送り")
        if attempt_id:
            store.transition_attempt(attempt_id, "REVIEW", "DECLINED", effect="none")
        return Outcome("declined", "見送りました．原本と共有済み内容は変更していません．", attempt_id=attempt_id)
    if state["status"] == "rejected":
        return Outcome("rejected", "候補出力前に停止しました．", attempt_id=attempt_id)
    if state["status"] == "unknown":
        return Outcome("unknown", state.get("message", "候補の出力状態を照合できません．"), attempt_id=attempt_id)
    message = ("非公開候補を出力しました．原本への取り込みと公開は別操作です．"
               if state["status"] == "gas_candidate_exported" else
               "候補を出力しましたが，履歴を確定できませんでした．再実行せず履歴を確認してください．")
    return Outcome(state["status"], message, selected_count=state["selected"],
                   unselected_count=state.get("unselected", 0), attempt_id=attempt_id)
