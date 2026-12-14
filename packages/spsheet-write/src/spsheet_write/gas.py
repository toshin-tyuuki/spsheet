"""Changes to Apps Script sources, written against the shared copy and applied to the originals.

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

The person sees the originals before and after, chooses the edits, and only then are the files
replaced, with a copy of the previous bytes kept beside the drop folder. Nothing here contacts Google.
"""
from bisect import bisect_right
from dataclasses import dataclass, replace
import difflib
import hashlib
import json
import os
import re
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
APPLYING = "適用中・結果未確認"
REVEALS = ("この選択を適用して共有すると，伏せていた値やその伏せ方がAIに見える形で変わります．"
           "選択を見直すか，原本を直接編集してください．")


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
        added = set()
        for number, edit in enumerate(self.edits, 1):
            check(isinstance(edit, dict) and set(edit) in ({"file", "old", "new"}, {"file", "new"})
                  and all(isinstance(v, str) for v in edit.values()),
                  f"変更{number}：file・old・new（新規ファイルは file・new）を文字列で指定してください．")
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

    def save(self, path):
        data = show(vars(self)).encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            f.write(data)

    def summary(self):
        lines = [f"目的　{self.purpose}", f"共有元　sources/{self.gas}/gas/"]
        for number, edit in enumerate(self.edits, 1):
            lines.append(f"変更{number}　{edit['file']}（{'変更' if 'old' in edit else '新規'}）")
            lines += ["- " + line for line in edit.get("old", "").splitlines()]
            lines += ["+ " + line for line in edit["new"].splitlines()]
        return "\n".join(lines)


def _folder(project_root, name):
    base = projects.direct(projects.direct(project_root / "sources") / projects.component(name))
    return projects.direct(base / "gas")


def locate(plan, texts, names):
    """(file, start, end, new) for each edit, in the shared text's coordinates."""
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
    folder = _folder(project_root, plan.gas)
    try:
        raw = (folder / "manifest.json").read_bytes()
        manifest = json.loads(raw)
        texts = {}
        for item in manifest["files"]:
            if item["status"] == "shared":
                data = projects.direct(folder.joinpath(*item["name"].split("/"))).read_bytes()
                if hashlib.sha256(data).hexdigest() != item["sha256"]:
                    raise ValueError
                texts[item["name"]] = data.decode("utf-8")
    except (OSError, ValueError, KeyError, TypeError):
        raise ReviewError("共有済みのGASを読めません．gas のフォルダ名を確認し，必要なら再共有を依頼してください．") from None
    locate(plan, texts, {item["name"] for item in manifest["files"]})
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


class Change:
    """A verified proposal: where each edit goes in the originals, and the state it relies on."""

    def __init__(self, store, project_root, plan, pseudonyms):
        self.store, self.project, self.plan, self.pseudonyms = store, project_root, plan, pseudonyms
        try:
            self.sid = share.spreadsheet_of(project_root, plan.gas, pseudonyms)
        except (OSError, ValueError):
            raise ReviewError("共有元のスプレッドシートを特定できません．gas のフォルダ名を確認してください．") from None
        self.folder = share.ensure_folder(project_root, self.sid)
        self.title = share._metadata(self.folder).get("title", "") if self.sid else STANDALONE
        manifest, self.files, self.raw = self.current()
        self.disclosure = manifest["disclosure"]
        names = set(self.files) | {name for name, _ in self.skipped}
        context = gas_redact.Context(pseudonyms, self.disclosure, self.sid, execution._FullBooks(store))
        results = {r.name: r for r in gas_redact.process(self.files, context)}
        expected = {f["name"]: f.get("sha256") for f in manifest["files"]}
        found = {name: hashlib.sha256(r.text.encode()).hexdigest() if r.text is not None else None
                 for name, r in results.items()}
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
            shared = share.verify(self.project, self.sid, self.pseudonyms)
            raw = (shared / "manifest.json").read_bytes()
            recorded = cell_exports.gas_originals(shared)
        except (OSError, ValueError):
            raise ReviewError("共有記録と照合できません．人にGASの再共有を依頼してください．") from None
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
        """{file: new original text} for the selected edits.

        Refuses a selection that does not parse, or whose redaction would show the AI a value it
        has only seen hidden: a label put where text is kept, or a hidden constant given a new role.
        """
        by_file = {}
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
        # What reshare publishes: exactly this checked redaction, if the originals still read as texts.
        self.verified = texts, results, frozenset(context.revealed)
        return {name: texts[name] for name in by_file}

    def preview(self, edit):
        """A unified diff of the originals for one edit, for the person only."""
        before = self.files.get(edit.file, "")
        after, _ = self._apply(before, edit.hunks)
        lines = difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=2)
        return [line for line in lines if not line.startswith(("---", "+++"))]

    def encode(self, name, text):
        data = self.raw.get(name)
        if data is None:
            return text.encode("utf-8")
        crlf = b"\r\n" in data
        check(not (crlf and re.search(rb"(?<!\r)\n", data)), f"{name} は改行コードが混在しているため変更できません．")
        body = (text.replace("\n", "\r\n") if crlf else text).encode("utf-8")
        return (b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b"") + body

    def apply(self, changed):
        """Replace the chosen files, keeping the previous bytes. Put everything back if one replace fails."""
        self.current()  # the release and the originals are still those the person reviewed
        data ={name: self.encode(name, text) for name, text in changed.items()}
        backups = projects.direct(self.folder / "backups")
        backups.mkdir(mode=0o700, exist_ok=True)
        backup = backups / projects.timestamp()
        backup.mkdir(mode=0o700)
        gas = projects.direct(self.folder / "gas")
        # What a person needs to undo the change by hand if the process stops part way.
        added = sorted(name for name in data if name not in self.raw)
        (backup / "changes.json").write_text(json.dumps(
            {"modified": sorted(name for name in data if name in self.raw), "added": added},
            ensure_ascii=False, indent=2), encoding="utf-8")
        for name in data:
            if name in self.raw:
                path = backup.joinpath("gas", *name.split("/"))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(self.raw[name])
        staged = {}
        for name, body in data.items():
            path = backup.joinpath("new", *name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as out:
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
            staged[name] = path
        done, created = [], []
        try:
            for name in data:
                target = gas
                for part in name.split("/")[:-1]:
                    target = projects.direct(target / part)
                    if not target.exists():
                        target.mkdir(mode=0o700)
                        created.append(target)
                target = projects.direct(target / name.rsplit("/", 1)[-1])
                if name not in self.raw and target.exists():
                    raise ReviewError(f"{name} が確認中に作成されました．")
                os.replace(staged[name], target)
                done.append((name, target))
        except BaseException as exc:
            # If putting a file back fails too, that error propagates: the result is then unknown.
            for name, target in reversed(done):
                if name in self.raw:
                    restore = backup / "restore.tmp"
                    restore.write_bytes(self.raw[name])
                    os.replace(restore, target)
                else:
                    target.unlink()
            for folder in reversed(created):
                folder.rmdir()
            if isinstance(exc, Exception) and not isinstance(exc, ReviewError):
                access.record_error(exc)
                raise ReviewError("原本を書き換えられなかったため，変更前の状態に戻しました．") from None
            raise
        shutil.rmtree(backup / "new", ignore_errors=True)
        return backup

    def reshare(self):
        """Publish the redaction compose checked, not a new one, with the same checks as request gas.

        The originals are read again and must be exactly the texts compose redacted; their bytes
        become the release record. Permission and limits are checked now, just before publishing.
        """
        texts, results, revealed = self.verified
        files, skipped, raw = share.read_sources(self.folder)
        if files != texts:
            raise ValueError("適用後の原本が確認した内容と一致しません．")
        if self.sid and self.store.mode(self.sid, "gas") == "禁止":
            raise ValueError("GASソースの共有が禁止されています．")
        bundle = share.Bundle(self.sid, self.title, self.folder, self.disclosure, self.plan.gas, results, skipped,
                              revealed, share.digests(raw))
        return execution.publish_gas(self.store, self.project, bundle, self.pseudonyms)


def review(change, on_apply, on_failure=None):
    """The person checks the originals before and after, chooses edits and applies them.

    on_failure(): an unexpected error in the window, so that closing it is not recorded as declined.
    """
    import tkinter as tk
    from tkinter import messagebox, ttk
    from spsheet_core import review_style as ui

    root = tk.Tk()
    root.title("GASの変更を確認  |  spsheet")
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
    status = tk.StringVar(root, value="原本の変更前後を確認し，適用する変更を選んでください．閉じると何も変更しません．")
    ttk.Label(frame, textvariable=status, wraplength=1000).pack(side="bottom", anchor="w", pady=(6, 0))
    level = "詳細" if change.disclosure == "full" else "限定"
    reshare = tk.BooleanVar(root, value=True)
    ttk.Checkbutton(frame, variable=reshare, text=f"適用後，変更後のGASを同じ開示レベル（{level}）でAIに再共有する").pack(
        side="bottom", anchor="w", pady=(6, 0))
    ui.divider(frame, side="bottom", pady=(8, 0))

    ttk.Label(frame, text="GASの変更を確認", style="Title.TLabel").pack(anchor="w")
    card = ttk.Frame(frame, style="Card.TFrame", padding=(12, 8))
    card.pack(fill="x", pady=(8, 8))
    target = f"{change.title or 'スプレッドシート'}（{change.sid}）" if change.sid else STANDALONE
    ttk.Label(card, text=f"案件　{change.project.name}　｜　対象　{target}", style="CardStrong.TLabel",
              wraplength=1000).pack(anchor="w")
    ttk.Label(card, text=f"目的（AIの記載）　{change.plan.purpose}", style="Card.TLabel", wraplength=1000).pack(anchor="w")
    ttk.Label(card, text=f"原本　{change.folder / 'gas'}　変更前のファイルは backups/ に保存します．",
              style="CardHint.TLabel", wraplength=1000).pack(anchor="w")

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
        count = len(chosen())
        apply_button.configure(state="normal" if count else "disabled", text=f"選択した変更を適用（{count} 件）")

    def submit():
        numbers = chosen()
        try:
            changed = change.compose(numbers)
        except ReviewError as exc:
            status.set(str(exc))
            return
        if not messagebox.askyesno("GASの変更を適用", f"{len(numbers)} 件の変更で {len(changed)} ファイルの原本を書き換えます．"
                                   "変更前のファイルは backups/ に保存します．適用しますか？", parent=root, default="no"):
            return
        status.set(on_apply(changed, reshare.get()))
        apply_button.destroy()
        close.configure(text="閉じる")

    close = ttk.Button(footer, text="今回は見送る", command=root.destroy)
    close.pack(side="left")
    apply_button = ttk.Button(footer, style="Primary.TButton", command=submit)
    apply_button.pack(side="right")
    refresh()
    root.bind("<Escape>", lambda _e: root.destroy())
    root.mainloop()


def process(store, plan, project, *, retry=False):
    """Verify, ask the person, apply and record. Messages never include original text."""
    if project is None:
        return "適用前に停止　GASの変更案は案件の changes/ に保存したものを指定してください．"
    root = projects.project(project)
    pseudonyms = cell_exports.project_pseudonyms(root)
    try:
        sid = share.spreadsheet_of(root, plan.gas, pseudonyms)
    except (OSError, ValueError):
        return "適用前に停止　共有元のスプレッドシートを特定できません．"
    book = sid or STANDALONE
    digest = store.claim_retry(plan, book) if retry else store.claim(plan, book)
    if not digest:
        return "前回の状態を確認できないため，再確認できません" if retry else "受付済み"
    outcome = {"status": "見送り"}

    def allowed():
        return not sid or store.mode(sid, "gas_edit") != "禁止"

    def on_apply(changed, reshare):
        try:
            check(allowed(), "許可が変更されました．適用を中止しました．")
            store.record(digest, APPLYING)
            outcome["status"] = APPLYING
            change.apply(changed)
        except ReviewError as exc:  # raised before any replace, or after putting every file back
            outcome["status"] = "適用前に停止"
            outcome["reason"] = str(exc)
            store.record(digest, "適用前に停止")
            return f"適用を中止しました．{exc}"
        except Exception as exc:
            access.record_error(exc)
            outcome["status"] = "結果未確認"
            store.record(digest, "結果未確認")
            return "適用結果を確認できません．配置フォルダと backups/ を確認してください．"
        store.record(digest, "確認して適用")
        outcome["status"] = "確認して適用"
        outcome["files"] = sorted(changed)
        if not reshare:
            return "原本に適用しました．AIに見せるには再共有してください．"
        try:
            outcome["shared"] = change.reshare()
            return "原本に適用し，変更後のGASをAIに再共有しました．"
        except (ValueError, OSError) as exc:
            access.record_error(exc)
            outcome["shared"] = None
            return "原本に適用しました．再共有はできませんでした．GASの共有をやり直してください．"

    def on_failure():
        # Only before anything was replaced: on_apply records its own outcome first.
        if outcome["status"] == "見送り":
            outcome.update(status="適用前に停止", reason="変更内容を検査できませんでした．原本は変更していません．",
                           unrecorded=True)

    try:
        if not allowed():
            store.record(digest, "禁止")
            return "禁止"
        change = Change(store, root, plan, pseudonyms)
        review(change, on_apply, on_failure)
    except ReviewError as exc:
        store.record(digest, "適用前に停止")
        return f"適用前に停止　{exc}"
    except Exception as exc:
        if outcome["status"] != "見送り":
            raise
        access.record_error(exc)
        store.record(digest, "適用前に停止")
        return "適用前に停止　変更案を確認できませんでした．"
    status = outcome["status"]
    if status == "見送り" or (status == "適用前に停止" and outcome.get("unrecorded")):
        store.record(digest, status)
    if status == "確認して適用":
        status += "　" + "・".join(outcome["files"])
        if "shared" in outcome:
            status += f"　sources/{plan.gas}/gas/ を再共有しました" if outcome["shared"] else "　再共有できませんでした"
    elif status == "適用前に停止":
        status += "　" + outcome["reason"]
    return status
