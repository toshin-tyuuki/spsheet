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

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass, replace
from itertools import accumulate
from operator import itemgetter

from spsheet_core import access, outcome, projects, receiver
from spsheet_get import cell_exports, gas_records, gas_redact, redact
from spsheet_get import gas as share

from .changes import LIMIT, ReviewError, check, show
from .plan import label

EDITABLE = (".gs", ".js")
ADDABLE = (".gs", ".js", ".html")
MAX_EDITS = 200
MAX_DIFF_WORK = 3_000_000  # token pairs looked at in one comparison, well under a second
STANDALONE = share.STANDALONE
# The labels sharing puts in place of a value. Other text in 〈 〉 is the author's own.
MARKER = re.compile(
    r"〈(?:秘密|不明|コメント|パス|クエリ|伏せ字|数式を非開示|除いた対象のID|仮名\d+|[^〈〉\s_]{1,20}_[0-9a-f]{6,})〉"
    r"|<spreadsheet-[0-9a-f]{6,}>|(?:シート|名前付き範囲)_[0-9a-f]{12,}"
)
TOKENS = re.compile(MARKER.pattern + r"|\w+|\s+|[^\w\s]")
UNSAFE = re.compile(r"[\\'\"`\n\r  ]|\$\{")
REVEALS = (
    "この候補を後で共有すると，伏せていた値やその伏せ方がAIに見える形で変わります．"
    "選択を見直すか，原本を直接編集してください．"
)


def _checked_manifest(plan, raw, *, bind=False):
    digest = hashlib.sha256(raw).hexdigest()
    # Only a fresh draft can acquire a base. Never silently rebase a saved plan.
    if digest != plan.manifest and not (bind and not plan.manifest):
        raise ReviewError(
            "変更案と現在共有しているGASが異なります．照合後に変更案を作り直してください．", reason="gas_plan_stale"
        )
    return digest


def _reproduction_books(manifest, recorded):
    """The books a candidate may show in detail, judged in gas_records.

    The judgment itself lives beside the private record it reads
    (``gas_records.reproduction_books``), so candidate creation and any other
    record check apply the same rule; this wrapper only maps its refusal onto
    the proposal-facing error type and reason.
    """
    try:
        return gas_records.reproduction_books(manifest, recorded)
    except gas_records.RecordRefused as exc:
        raise ReviewError(str(exc), reason=exc.reason) from None


def _candidate_digest(files):
    """Hash the same ordered path/body framing for the reviewed and the placed tree.

    Folder names are case-folded for both order and content: a case-insensitive file system keeps
    one spelling of a folder that two candidate paths share.
    """
    digest = hashlib.sha256()
    framed = []
    for name, body in files:
        folder, slash, leaf = name.rpartition("/")
        framed.append((folder.casefold() + slash + leaf, body))
    for name, body in sorted(framed):
        encoded = name.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
        digest.update(len(body).to_bytes(8, "big"))
        digest.update(body)
    return digest.hexdigest()


def _candidate_tree_digest(folder):
    return _candidate_digest(
        (path.relative_to(folder).as_posix(), path.read_bytes()) for path in folder.rglob("*") if path.is_file()
    )


class _TooLarge(Exception):
    pass


class _Matcher(difflib.SequenceMatcher):
    """SequenceMatcher that spends a shared budget: on repeated tokens its work is up to cubic."""

    def __init__(self, before, after, budget):
        super().__init__(None, before, after, autojunk=False)
        self.budget = budget
        self.costs = list(accumulate((1 + len(self.b2j.get(token, ())) for token in before), initial=0))

    def find_longest_match(self, alo, ahi, blo, bhi):
        self.budget[0] -= self.costs[ahi] - self.costs[alo]
        if self.budget[0] < 0:
            raise _TooLarge
        return super().find_longest_match(alo, ahi, blo, bhi)


def _changes(before, after, replaceable=lambda start, end: True):
    """The (i1, i2, j1, j2) of each region where the token lists differ.

    The shared start and end are skipped. When the rest takes too much work to compare token by
    token, it is aligned line by line first. A region that is still too much counts as replaced
    as a whole if replaceable(i1, i2) allows it; otherwise _TooLarge is raised.
    """
    head, tail, limit = 0, 0, min(len(before), len(after))
    while head < limit and before[head] == after[head]:
        head += 1
    while tail < limit - head and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    old, new = before[head : len(before) - tail], after[head : len(after) - tail]

    def compare(old, new, budget):
        try:
            return [tuple(places) for tag, *places in _Matcher(old, new, budget).get_opcodes() if tag != "equal"]
        except _TooLarge:
            return None

    found = compare(old, new, [MAX_DIFF_WORK])
    if found is None:
        found, budget = [], [MAX_DIFF_WORK]
        rows, others = _lines(old), _lines(new)
        at, to = (list(accumulate(map(len, lines), initial=0)) for lines in (rows, others))
        for i1, i2, j1, j2 in compare(rows, others, budget) or [(0, len(rows), 0, len(others))]:
            a, b, c, d = at[i1], at[i2], to[j1], to[j2]
            inner = compare(old[a:b], new[c:d], budget)
            if inner is None:
                if not replaceable(head + a, head + b):
                    raise _TooLarge
                inner = [(0, b - a, 0, d - c)]
            found.extend((a + k1, a + k2, c + l1, c + l2) for k1, k2, l1, l2 in inner)
    return [(i1 + head, i2 + head, j1 + head, j2 + head) for i1, i2, j1, j2 in found]


def _whole(regions, inside):
    """The regions, taken out to the edges of the hidden tokens they end in and joined where they meet.

    inside(i) is the (start, end) index of the hidden token that index i splits, or None. The last
    item of each result says whether the region was taken out. Tokens between two regions are equal.
    """
    found = []
    for i1, i2, j1, j2 in regions:
        first, last = inside(i1), inside(i2)
        start, stop = first[0] if first else i1, last[1] if last else i2
        if found and start <= found[-1][1]:
            found[-1][1], found[-1][3], found[-1][5] = stop, i2, j2
        else:
            found.append([start, stop, i1, i2, j1, j2])
    return [
        (start, stop, j1 - (i1 - start), j2 + (stop - i2), start < i1 or i2 < stop)
        for start, stop, i1, i2, j1, j2 in found
    ]


def _lines(tokens):
    """Tokens grouped into hashable lines."""
    rows, row = [], []
    for token in tokens:
        row.append(token)
        if "\n" in token:
            rows.append(tuple(row))
            row = []
    return [*rows, tuple(row)] if row else rows


@dataclass
class GasPlan:
    gas: str  # the shared folder under sources/: its label or the standalone folder
    purpose: str
    edits: list  # {"file", "old", "new"} replaces old; {"file", "new"} adds a file
    manifest: str = ""  # SHA-256 of the shared manifest.json the edits were written against

    def __post_init__(self):
        check(
            share.is_standalone(self.gas) or redact.is_book_folder_name(self.gas),
            "gas には共有先フォルダ名（sources/ の下の spreadsheet-…，独立型スクリプト，独立型スクリプト-名前）を指定してください．",
        )
        check(label(self.purpose, 300), "purpose に目的を300文字以内で指定してください．")
        check(isinstance(self.manifest, str) and re.fullmatch(r"(?:[0-9a-f]{64})?", self.manifest))
        check(
            isinstance(self.edits, list) and 0 < len(self.edits) <= MAX_EDITS,
            f"edits に1～{MAX_EDITS}件の変更を指定してください．",
        )
        self.edits = [dict(edit) if isinstance(edit, dict) else edit for edit in self.edits]
        added = set()
        for number, edit in enumerate(self.edits, 1):
            check(
                isinstance(edit, dict)
                and set(edit) in ({"file", "old", "new"}, {"file", "new"})
                and all(isinstance(v, str) for v in edit.values()),
                f"変更 {number}：file・old・new（新規ファイルは file・new）を文字列で指定してください．",
            )
            for field in ("old", "new"):
                if field in edit:
                    edit[field] = edit[field].replace("\r\n", "\n")
                    check("\r" not in edit[field], "裸のCRを含む変更案は使用できません．")
            name = edit["file"]
            try:
                parts = [projects.component(part) for part in name.split("/")]
            except ValueError:
                parts = []
            check(
                parts and len(parts) <= share.MAX_DEPTH and name != share.MANIFEST,
                f"変更 {number}：ファイル名を確認してください．",
            )
            if "old" in edit:
                check(
                    name.lower().endswith(EDITABLE),
                    f"変更 {number}：既存のファイルで変更できるのは .gs と .js だけです．"
                    "HTMLとappsscript.jsonは人が直接編集してください．",
                )
                check(edit["old"] and edit["old"] != edit["new"], f"変更 {number}：old と new を確認してください．")
            else:
                check(
                    name.lower().endswith(ADDABLE) and name not in added and edit["new"].strip(),
                    f"変更 {number}：追加できるのは内容のある .gs・.js・.html を各1件です．",
                )
                added.add(name)
        share.validate_relative_names([edit["file"] for edit in self.edits])

    def save(self, path):
        data = show(vars(self)).encode("utf-8")
        check(len(data) <= LIMIT, "変更案が大きすぎます．")
        path.parent.mkdir(parents=True, exist_ok=True)
        projects.write_new(path, data)

    def summary(self):
        lines = [f"目的　{self.purpose}", f"共有元　sources/{self.gas}/releases/（共有記録と照合済み）"]
        for number, edit in enumerate(self.edits, 1):
            lines.append(f"変更 {number}　{edit['file']}（{'変更' if 'old' in edit else '新規'}）")
            lines += ["- " + line for line in edit.get("old", "").splitlines()]
            lines += ["+ " + line for line in edit["new"].splitlines()]
        return "\n".join(lines)


def _folder(project_root, name):
    project = projects.project(project_root.name)
    pseudonyms = cell_exports.project_pseudonyms(project, create=False)
    sid = share.spreadsheet_of(project, name, pseudonyms)
    return share.verified_contents(project, sid, pseudonyms, standalone=name)


def _same_place(name, other):
    """Whether two files cannot exist side by side (same name, letter case, or file and folder)."""
    a, b = (unicodedata.normalize("NFC", path).casefold().split("/") for path in (name, other))
    depth = min(len(a), len(b))
    return a[:depth] == b[:depth]


def locate(plan, texts):
    """(file, start, end, new) for each edit, in the shared text's coordinates."""
    try:
        share.validate_relative_names(set(texts) | {edit["file"] for edit in plan.edits})
    except ValueError as exc:
        raise ReviewError(str(exc), reason="request_invalid") from None
    spans, located = {}, []
    for number, edit in enumerate(plan.edits, 1):
        name = edit["file"]
        if "old" in edit:
            text = texts.get(name)
            check(
                text is not None, f"変更 {number}：{name} は共有されていないため変更できません．", "gas_patch_mismatch"
            )
            start = text.find(edit["old"])
            check(
                start >= 0 and text.find(edit["old"], start + 1) < 0,
                f"変更 {number}：old が {name} の中で一度だけ現れる文字列になっていません．前後の行を含めてください．",
                "gas_patch_mismatch",
            )
            end = start + len(edit["old"])
            check(
                all(end <= s or e <= start for s, e in spans.get(name, ())),
                f"変更 {number}：同じ箇所を変更する別の変更と重なっています．",
            )
            spans.setdefault(name, []).append((start, end))
        else:
            check(
                name not in texts and name not in spans and not any(n.startswith(name + "/") for n in texts),
                f"変更 {number}：{name} は既にあります．",
                "gas_patch_mismatch",
            )
            start = end = 0
        located.append((name, start, end, edit["new"]))
    return located


def with_base(project_root, plan):
    """Check a draft against the current shared copy and record which release it is written against."""
    if receiver.enabled():
        if not plan.manifest:
            raise ReviewError(
                "受信プロセスを使ってGASの変更案を作成するには，--verify で得た public_artifact_ref.sha256 "
                "を下書きの manifest に指定してください．",
                reason="write_arguments_invalid",
            )
        # Only the receiver can resolve the active release and verify its receipt.
        return plan
    try:
        _, raw, files = _folder(project_root, plan.gas)
        texts = {name: data.decode("utf-8") for name, data in files.items()}
    except share.VerifyFailed as exc:
        raise ReviewError("再共有せず，管理者にGASの共有履歴の照合を依頼してください．", reason=exc.reason) from None
    except sqlite3.Error:
        raise ReviewError("GASの共有記録を読み出せません．管理者に確認してください．", reason="history_db") from None
    except OSError, ValueError, KeyError, TypeError:
        raise ReviewError("gas のフォルダ名と共有記録を確認してください．", reason="gas_release_mismatch") from None
    digest = _checked_manifest(plan, raw, bind=True)
    locate(plan, texts)
    return replace(plan, manifest=digest)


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
            raise ReviewError("伏せた結果と原本の対応を確認できません．", reason="gas_redaction_changed")

    def position(self, offset):
        """The original offset for a shared offset, or None inside a hidden token."""
        i = bisect_right(self.out, offset) - 1
        if self.out[i] == offset:
            return self.orig[i]
        return self.orig[i] + offset - self.out[i] if self.verbatim[i] else None

    def hidden(self, offset):
        """The shared (start, end) of the hidden token around an offset, or None at an edge or in plain text."""
        i = bisect_right(self.out, offset) - 1
        return None if self.out[i] == offset or self.verbatim[i] else (self.out[i], self.out[i + 1])


@dataclass
class Edit:
    number: int
    file: str
    added: bool
    hunks: list  # (original start, original end, order key, original text, [(start, end, label)] restored)
    substitutions: list  # (label, original value)
    problem: str | None = None  # shown to the person only: it depends on hidden values or unshared files
    hidden_removed: int = 0  # hidden tokens the edit deletes, of which...
    secrets_removed: int = 0  # ...credentials


@dataclass(frozen=True)
class GasReviewVM:
    manifest: str
    selection: tuple[int, ...]
    files: tuple[tuple[str, bytes], ...]

    def lines(self, original, names=None):
        """A diff of the exact candidate bytes against the originals, for the person only."""
        for name, data in self.files:
            if names is not None and name not in names:
                continue
            before = original.get(name, b"")
            yield f"◆ {name}"
            yield from _diff_lines(before.decode("utf-8-sig"), data.decode("utf-8-sig"))


def _source_lines(text):
    # str.splitlines() also swallows JS line separators and form feeds:
    # two different scripts could otherwise have an empty diff.
    return text.replace("\r\n", "\n").removesuffix("\n").split("\n") if text else []


def _diff_lines(before: str, after: str) -> list[str]:
    return list(difflib.unified_diff(_source_lines(before), _source_lines(after), lineterm="", n=2))[2:]


def encoding_label(data):
    bom = "BOMあり" if data.startswith(b"\xef\xbb\xbf") else "BOMなし"
    ending = "CRLF" if b"\r\n" in data else "LF" if b"\n" in data else "改行なし"
    last = "末尾改行あり" if data.endswith(b"\n") else "末尾改行なし"
    return f"UTF-8 {bom}　{ending}　{last}"


class Change:
    """A verified proposal: where each edit goes in the originals, and the state it relies on."""

    def __init__(self, store, project_root, plan, pseudonyms, source=None):
        self.store, self.project, self.plan, self.pseudonyms = store, project_root, plan, pseudonyms
        if source is None:
            # Resolve the already-shared source read-only. Registration and folder
            # creation belong to sharing, never to a candidate proposal (B2).
            try:
                sid = share.spreadsheet_of(project_root, plan.gas, pseudonyms)
                folder = share.existing_folder(project_root, sid, standalone=plan.gas if not sid else STANDALONE)
                source_id = gas_records.gas_source_id(project_root, sid, folder, register=False)
            except OSError, ValueError:
                raise ReviewError(
                    "共有元と gas のフォルダ名を確認してください．", reason="gas_source_changed"
                ) from None
            source = (sid, folder, source_id)
        self.sid, self.folder, self.source_id = source
        self.title = share.metadata(self.folder).get("title", "") if self.sid else plan.gas
        manifest, self.files, self.raw = self.current()
        self.release_id = manifest["release_id"]
        self.disclosure = manifest["disclosure"]
        # Confirmation starts here. The reproduction below observes the current policy
        # revision of each reference it actually shows in detail; a change to one of those
        # from now until the output is finalised stops the candidate (recheck_reproduction
        # and export_candidate). Settings changed between sharing and here never enter the
        # reproduction set, which for a recorded release is exactly the share-time set.
        self.book_revisions = gas_redact.BookRevisions(store)
        plain = _reproduction_books(manifest, self.recorded_books)
        self._recorded_books = plain
        self.reproduction_books = plain
        results = self._reproduce(manifest, self.files, self.reproduction_books)
        aliases = {}
        approved = {f["name"] for f in manifest["files"]}
        for name in approved:
            result = results[name]
            for key, values in result.aliases.items():
                aliases.setdefault(key, set()).update(values)
        self.shared = {name: results[name].text for name in approved}
        self.pieces = {name: results[name].pieces for name in approved}
        located = locate(plan, self.shared)
        unshared = (set(self.files) | {name for name, _ in self.skipped}) - set(self.shared)
        # Checks that do not depend on hidden values answer the AI at once. Anything that does is
        # shown to the person in the window: an immediate answer would let the AI probe the values.
        proposed = dict(self.shared)
        for name, start, end, new in sorted(located, key=lambda item: item[1], reverse=True):
            proposed[name] = proposed.get(name, "")[:start] + new + proposed.get(name, "")[end:]
        for name in {item[0] for item in located}:
            check(
                not name.lower().endswith(EDITABLE) or not gas_redact.parse(proposed[name])[0].root_node.has_error,
                f"変更後の {name} を解析できません．構文を確認してください．",
            )
        self.edits, scripts = [], {}
        for number, (name, start, end, new) in enumerate(located, 1):
            if start == end == 0 and name not in self.shared:
                edit = Edit(number, name, True, [], [])
                edit.hunks.append((0, 0, (0, 0), *self._restore(edit, new, aliases)))
                # Shown to the person only: the AI must not learn the names of files that were not shared.
                if any(_same_place(name, other) for other in unshared):
                    edit.problem = "共有していない原本と名前が重なるため，追加できません．"
            else:
                if name not in scripts:
                    scripts[name] = Script(results[name], self.files[name])
                edit = self._map(number, scripts[name], name, start, end, new, aliases)
            self.edits.append(edit)

    def current(self):
        """(manifest, original texts, original bytes) after checking the release record and the originals."""
        try:
            shared, raw, _ = share.verified_contents(
                self.project,
                self.sid,
                self.pseudonyms,
                store=self.store,
                standalone=self.plan.gas if not self.sid else STANDALONE,
            )
            recorded, self.recorded_books = gas_records.gas_originals_and_books(shared)
        except share.VerifyFailed as exc:
            raise ReviewError(
                "再共有せず，管理者にGASの共有履歴の照合を依頼してください．", reason=exc.reason
            ) from None
        except OSError, ValueError:
            raise ReviewError(
                "共有記録と照合できません．管理者に確認してください．", reason="gas_release_mismatch"
            ) from None
        _checked_manifest(self.plan, raw)
        files, self.skipped, originals = share.read_sources(self.folder)
        if recorded is None:
            raise ReviewError(
                "共有時の原本の記録がありません．人が内容を確認して再共有してください．", reason="gas_redaction_changed"
            )
        if recorded != share.digests(originals):
            raise ReviewError(
                "共有後に原本が変更されました．人が配置先と原本を確認してください．", reason="gas_source_changed"
            )
        return json.loads(raw), files, originals

    def _reproduce(self, manifest, files, books):
        """Redact ``files`` with ``books`` and require exactly the shared texts.

        ``books`` is the pure disclosure decision (the recorded set); the
        revision sink travels beside it on the context, so a book is observed
        when this reproduction actually shows it -- first in __init__, which
        fixes the baseline -- and never by membership alone.
        """
        context = gas_redact.Context(
            self.pseudonyms, manifest["disclosure"], self.sid, books, revisions=getattr(self, "book_revisions", None)
        )
        results = {r.name: r for r in gas_redact.process(files, context)}
        expected = {f["name"]: f.get("sha256") for f in manifest["files"]}
        found = {
            name: hashlib.sha256(results[name].text.encode()).hexdigest()
            for name in expected
            if name in results and results[name].text is not None
        }
        if found != expected:
            raise ReviewError(
                "共有時の伏せた結果を再現できません．原本が変わったか，構造を再取得して"
                "仮名が変わった場合があります．最新の共有から案を作り直してください．",
                reason="gas_redaction_changed",
            )
        return results

    def _book_revisions_changed(self):
        """Whether a reference shown in detail at confirmation start has since changed.

        Only books actually observed then are compared (the bound book is checked through
        the gas_edit prohibition instead, as at sharing time); unselected or excluded
        references were never observed and are not pulled in here.
        """
        revisions = getattr(self, "book_revisions", None)
        return revisions is not None and revisions.changed(set(revisions.versions) - {self.sid})

    def recheck_reproduction(self):
        """Re-verify the release, originals, redaction and referenced revisions before output.

        current() re-checks the release record, the plan's manifest and the originals'
        digests; this also re-runs the redaction with the share-time set, so a change in the
        pseudonym index or a newly resolved reference since the review stops the candidate
        instead of being silently widened or narrowed. A policy-revision change to a
        reference shown in detail since confirmation started likewise stops it: the
        reproduction set itself does not move, but the candidate is not output on a
        superseded setting.
        """
        manifest, files, _ = self.current()
        recorded = _reproduction_books(manifest, getattr(self, "recorded_books", None))
        if recorded != getattr(self, "_recorded_books", None):
            raise ReviewError("共有時に開示した参照先が変わりました．", reason="gas_redaction_changed")
        self._reproduce(manifest, files, recorded)
        if self._book_revisions_changed():
            raise ReviewError(
                "参照先の設定が確認中に変更されました．候補を出力しません．", reason="gas_redaction_changed"
            )
        return manifest, files

    def _restore(self, edit, text, aliases):
        """The text with each label replaced by the one original value it stands for.

        Returns the text and where each restored value is in it. A label that stands for no value,
        several values, a credential, or a value that needs escaping stays as written and marks the
        edit as not applicable.
        """
        out, spans, pos, shift = [], [], 0, 0
        for match in MARKER.finditer(text):
            label = match.group(0)
            values = aliases.get(label, ())
            value = next(iter(values)) if len(values) == 1 else None
            if value is None or UNSAFE.search(value) or gas_redact.contains_secret(value):
                edit.problem = f"{label} は原本の値に置き換えられません．"
                value = label
            else:
                edit.substitutions.append((label, value))
            out.append(text[pos : match.start()])
            start = match.start() + shift
            shift += len(value) - len(label)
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

        def shown(start, end):
            """Whether the tokens are all shared as written, so that writing them again changes nothing else."""
            first, last = script.position(offsets[start]), script.position(offsets[end])
            if first is None or last is None:
                return False
            return all(
                script.verbatim[i] for i in range(bisect_left(script.orig, first), bisect_left(script.orig, last))
            )

        try:
            regions = _changes(before, after, shown)
        except _TooLarge:
            raise ReviewError(
                f"変更 {number}：{name} の変更範囲は，伏せ字や仮名を含み，大きすぎて比べられません．変更する箇所ごとに分けてください．",
                reason="request_invalid",
            ) from None
        index = {offset: i for i, offset in enumerate(offsets)}

        def inside(i):
            """The hidden token around a place, as in the quotes that '〈秘密〉' and its replacement share."""
            span = script.hidden(offsets[i])
            return (index[span[0]], index[span[1]]) if span and index.keys() >= set(span) else None

        for i1, i2, j1, j2, widened in _whole(regions, inside):
            first, last = script.position(offsets[i1]), script.position(offsets[i2])
            kept = set(MARKER.findall("".join(before[i1:i2]))) & set(after[j1:j2]) if widened else set()
            # A sheet's name beside the change, as in 'シート_…'!B2, is restored. Other labels stand for the whole text.
            check(
                first is not None and last is not None and not any(re.match("〈(?!未解決)", label) for label in kept),
                f"変更 {number}：{name} の伏せ字・仮名の一部だけを変更しています．伏せた値はまとめて残すか置き換えてください．",
            )
            for i in range(bisect_left(script.orig, first), bisect_left(script.orig, last)):
                token = script.text[script.out[i] : script.out[i + 1]]
                if not script.verbatim[i] and script.orig[i + 1] <= last and kept.isdisjoint(MARKER.findall(token)):
                    edit.hidden_removed += 1
                    edit.secrets_removed += gas_redact.SECRET in token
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
            spans.append(
                (size, size + len(value), first, last, [(size + s, size + e, label) for s, e, label in restored])
            )
            size += len(value)
            pos = last
        out.append(text[pos:])
        return "".join(out), spans

    def _keeps_hidden(self, name, pieces, spans):
        """Whether every token the AI saw hidden is hidden the same way, and restored values show only their labels.

        pieces are the new redaction's (original, shared) tokens. A token outside the edits must be
        the same token as before, and if it was hidden, hidden with the same text. A token in an edit
        is the AI's own text, with text shared as written around it, as in a line turned into a comment;
        one that holds a restored value must read exactly as the AI wrote it.
        """
        before, unseen, pos = {}, [], 0
        for original, shown in self.pieces.get(name, ()):
            if original:  # an empty gap carries nothing, and would hide the token at the same offset
                before[pos] = (original, shown)
                if original != shown:
                    unseen.append((pos, pos + len(original)))
            pos += len(original)

        def seen(start, end):
            """Whether the AI saw all of this part of the original as written."""
            i = bisect_left(unseen, (end,)) - 1
            return start >= end or i < 0 or unseen[i][1] <= start

        pos = cursor = shift = 0
        for original, shown in pieces:
            a, b = pos, pos + len(original)
            pos = b
            if not original:
                continue
            # Both streams are ordered. Retire completed hunks once, including
            # deletions at the left boundary, before testing overlapping spans.
            while cursor < len(spans) and spans[cursor][1] <= a:
                start, end, first, last, _ = spans[cursor]
                shift += (end - start) - (last - first)
                cursor += 1
            touched = spans[cursor : bisect_left(spans, b, lo=cursor, key=itemgetter(0))]
            if not touched:
                old = before.get(a - shift)
                if old is None or old[0] != original or (old[0] != old[1] and old[1] != shown):
                    return False
                continue
            within = len(touched) == 1 and touched[0][0] <= a and b <= touched[0][1]
            restored = [r for s in touched for r in s[4] if r[0] < b and a < r[1]]
            if not restored:
                # The parts of the token before, between and after the edits, in the original.
                edges = [touched[0][2] - max(0, touched[0][0] - a), *(p for s in touched for p in s[2:4])]
                edges.append(touched[-1][3] + max(0, b - touched[-1][1]))
                if not (within or all(map(seen, edges[::2], edges[1::2]))):
                    return False
                continue
            if not within or any(r[0] < a or b < r[1] for r in restored):
                return False
            expected = original
            for start, end, label in sorted(restored, reverse=True):
                expected = expected[: start - a] + label + expected[end - a :]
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
        check(
            selected and all(type(n) is int and 1 <= n <= len(self.edits) for n in selected),
            "候補に含める変更を確認してください．",
        )
        selection = tuple(sorted(number - 1 for number in selected))
        for edit in self.edits:
            if edit.number in selected:
                check(edit.problem is None, f"変更{edit.number}：{edit.problem}")
                by_file.setdefault(edit.file, []).extend(edit.hunks)
        texts, layout = dict(self.files), {}
        for name, hunks in by_file.items():
            texts[name], layout[name] = self._apply(texts.get(name, ""), hunks)
        context = gas_redact.Context(
            self.pseudonyms,
            self.disclosure,
            self.sid,
            self.reproduction_books,
            revisions=getattr(self, "book_revisions", None),
        )
        results = gas_redact.process(texts, context)
        for result in results:
            if result.name not in by_file:
                # Redaction depends on how names are used in every file: unchanged files must read the same.
                if result.name in self.shared:
                    check(result.text == self.shared[result.name], REVEALS)
                continue
            if result.text is None:
                raise ReviewError(
                    f"変更後の {result.name} を解析できません．選択を見直してください．", reason="request_invalid"
                )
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
        return _diff_lines(before, after)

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
        check(
            changed is self.composed and changed.manifest == self.plan.manifest,
            "候補が変わりました．最終差分を確認し直してください．",
        )
        data = dict(changed.files)
        manifest = {
            "format": "spsheet-gas-candidate-v1",
            "candidate_id": candidate_id,
            "project_id": gas_records.gas_project_id(self.project, create=False),
            "source_id": self.source_id,
            "release_id": self.release_id,
            "base_manifest_sha256": self.plan.manifest,
            "selected_edit_ids": list(changed.selection),
            "original_sha256": share.digests({name: self.raw[name] for name in data if name in self.raw}),
            "candidate_sha256": share.digests(data),
        }
        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        data["manifest.json"] = manifest_bytes
        return data, _candidate_digest(data.items())

    def export_candidate(self, changed, candidate_id, expected_digest, *, on_placed, artifact=None):
        """Write an immutable private candidate without modifying the source or published copy.

        artifact is the one (bytes, digest) generation the caller already recorded in the
        intent; reusing it keeps the placed bytes and the recorded hash from the same
        generation. The final rechecks below (originals, registration, permission) stay.
        """
        check(re.fullmatch(r"[0-9a-f]{32}", candidate_id), "候補識別子を確認してください．")
        if artifact is None:
            data, artifact_digest = self.candidate_artifact(changed, candidate_id)
        else:
            data, artifact_digest = artifact
            check(
                changed is self.composed and changed.manifest == self.plan.manifest,
                "候補が変わりました．最終差分を確認し直してください．",
            )
        check(expected_digest == artifact_digest, "承認済み候補の内容が変わりました．")
        home = projects.direct(access.home())
        sources = projects.direct(home / "sources")
        private = projects.direct(share.private_root(self.project, create=False))
        root = projects.direct(private / "candidates")
        # Create each component separately: parents=True would apply the process umask to
        # intermediate directories and can leave a readable tree under umask 022.
        parents = (home, sources)
        for folder in (*parents, private, root):
            if not folder.exists():
                folder.mkdir(mode=0o700)
            if not share.verify_release_acl((folder,), read_only_parents=parents):
                raise ReviewError("候補の非公開領域を安全に確認できません．", reason="gas_candidate_acl")
        stage = projects.direct(root / f".stage-{candidate_id}")
        final = projects.direct(root / candidate_id)
        stage.mkdir(mode=0o700)
        if not share.verify_release_acl((*parents, private, root, stage), read_only_parents=parents):
            shutil.rmtree(stage, ignore_errors=True)
            raise ReviewError("候補の非公開領域を安全に確認できません．", reason="gas_candidate_acl")
        try:
            for name, body in data.items():
                share.write_private(stage, name, body)
            if not share.verify_release_acl(
                (*parents, private, root, stage, *stage.rglob("*")), read_only_parents=parents
            ):
                raise ReviewError("候補のファイル権限を安全に確認できません．", reason="gas_candidate_acl")
            # Verify again after staging, not twice before writing. The DB
            # fence serializes local policy changes, not external editors.
            self.recheck_reproduction()
            try:
                current_source = gas_records.gas_source_id(self.project, self.sid, self.folder, register=False)
            except OSError, ValueError:
                current_source = None
            if current_source != self.source_id:
                raise ReviewError("原本の登録が変更されました．", reason="gas_source_changed")
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                if self.sid and self.store.mode(self.sid, "gas_edit") == "禁止":
                    raise ReviewError("許可が変更されたため候補を出力しません．", reason="forbidden")
                # Last check inside the fence, immediately before the rename: a referenced
                # book whose setting changed since confirmation started stops the output.
                if self._book_revisions_changed():
                    raise ReviewError(
                        "参照先の設定が変更されたため候補を出力しません．", reason="gas_redaction_changed"
                    )
                os.rename(stage, final)
                on_placed()
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        # A failure after rename is a possibly completed output. Keep it and leave the
        # durable intent unresolved for reconciliation; never retry into a second candidate.
        if (
            not share.verify_release_acl((*parents, private, root, final, *final.rglob("*")), read_only_parents=parents)
            or _candidate_tree_digest(final) != artifact_digest
        ):
            raise RuntimeError("候補は配置されましたが，内容または権限を照合できません．")
        return candidate_id


def _check_gas_vetoes(store, book, edits, zero_based_selection):
    """Recheck persisted rejections at the candidate-intent transaction boundary."""
    selected = {number + 1 for number in zero_based_selection}
    denied = selected.intersection(store.gas_vetoes(book, edits))
    if denied:
        raise ReviewError("却下された変更が選択に含まれています．画面を開き直して確認してください．", reason="vetoed")


def gas_change_unsaved_items(
    initial_selection, current_selection, *, vetoed=(), feedback_texts=(), feedback_sent=False
):
    """Items that closing the GAS candidate review without exporting would lose."""
    from spsheet_core import task_shell

    return task_shell.unsaved_items(
        selection_changed=task_shell.selection_differs(set(initial_selection), set(current_selection), ignored=vetoed),
        feedback_texts=feedback_texts,
        feedback_sent=feedback_sent,
    )


def review(change, on_export, on_failure=None):
    """The person selects edits, sees each one in the originals, and exports the composed selection.

    on_failure(): an unexpected error in the window, so that closing it is not recorded as declined.
    """
    import tkinter as tk
    from tkinter import messagebox, ttk

    from spsheet_core import review_style as ui
    from spsheet_core import task_shell
    from spsheet_core.feedback import Feedback

    shell = task_shell.TaskReviewShell()
    root = shell.root
    vetoed = set(getattr(change, "vetoed", ()))
    on_reject = getattr(change, "on_reject", None)
    root.title("GAS候補の作成  |  spsheet")
    ui.configure(root)
    ui.fit_window(root, 1080, 720, min_width=760, min_height=480, roomy=True)

    def finish(message):
        # Display the executor-only outcome until acknowledged. A terminal
        # review (including a failed one) must not offer a second export.
        body.destroy()
        # Nothing typed from here on would reach the AI.
        feedback.set_visible(False)
        feedback.toggle.configure(state="disabled")
        apply_button.destroy()
        reject_button.destroy()
        status.set(message)
        decline.configure(text="閉じる", command=root.destroy)
        shell.bind_window(root.destroy)
        shell.mark_committed()

    def failed(_type, exc, _traceback):
        access.record_error(exc)
        for child in root.winfo_children():
            if isinstance(child, tk.Toplevel):
                child.destroy()
        finish("処理を継続できません．再出力せず，履歴と候補の有無を確認してください．")
        if on_failure:
            on_failure()

    root.report_callback_exception = failed
    from spsheet_core import review_frame

    outer = ttk.Frame(root, padding=(18, 14))
    outer.pack(fill="both", expand=True)
    target = f"{change.title or 'スプレッドシート'}（{change.sid}）" if change.sid else change.plan.gas
    layout = review_frame.build(
        outer,
        "GAS変更候補を確認",
        [
            (f"案件　{change.project.name}　｜　対象　{target}", "CardStrong.TLabel"),
            (f"目的　{change.plan.purpose}", "Card.TLabel"),
            ("出力先　非公開フォルダ（原本への反映と共有は別操作）", "CardHint.TLabel"),
        ],
    )
    frame = layout.body
    encoding_info = {}

    def encoding_tooltip():
        if not encoding_info:
            return ""
        return "文字コード・改行形式（既存ファイルは維持）\n" + "\n".join(encoding_info.values())

    status = tk.StringVar(root, value="候補に含める変更を選んでください．")
    status_label = ttk.Label(frame, textvariable=status, style="Status.TLabel", wraplength=ui.px(frame, 1000))
    status_label.pack(side="bottom", anchor="w", pady=(6, 0))
    ui.wrap_to(status_label, frame, 40)
    ui.tooltip(status_label, encoding_tooltip)
    feedback = Feedback(layout.options, [f"変更 {edit.number}" for edit in change.edits])

    body = ttk.PanedWindow(frame, orient="horizontal")
    body.pack(fill="both", expand=True)
    choices = ui.ScrollableFrame(body)
    choices.canvas.configure(width=ui.px(root, 280))
    # ttk.Checkbutton takes no wraplength of its own; its style does. A file name must stay readable.
    choices.canvas.bind(
        "<Configure>",
        lambda event: ttk.Style(root).configure("Wrap.TCheckbutton", wraplength=max(120, event.width - 36)),
        add="+",
    )
    body.add(choices, weight=0)
    pane = ttk.Frame(body)
    details_frame = ttk.Frame(pane)
    details_frame.pack(side="top", fill="both", expand=True)
    details = ui.text_box(details_frame, readonly=True, mono=True, wrap="none", scroll="yx", padx=10, pady=8)
    details.pack(side="left", fill="both", expand=True)

    def configure_diff_tags(widget):
        widget.tag_configure("heading", font=ui.BOLD_FONT, foreground=ui.BLUE)
        widget.tag_configure("add", background=ui.OK_BG, foreground=ui.OK_FG)
        widget.tag_configure("remove", background=ui.DANGER_BG, foreground=ui.DANGER_FG)

    def diff_line_tag(line, *, heading=False):
        if heading and line.startswith("◆"):
            return "heading"
        return "add" if line.startswith("+") else "remove" if line.startswith("-") else ()

    configure_diff_tags(details)
    details.tag_configure("note", foreground=ui.WARN_FG)
    # Configured last, so it wins over the diff colours of an unselected edit.
    details.tag_configure("excluded", foreground=ui.MUTED, background=ui.SUBTLE)
    # Edits that meet in one file can combine into text no single edit shows (12 and 13 make 123).
    merged = ttk.Frame(pane)
    merged_label = ttk.Label(merged, text="合成差分（同じファイルの複数変更）", style="Strong.TLabel")
    merged_label.pack(anchor="w")
    ui.tooltip(
        merged_label,
        "同じファイルの複数変更が隣り合うと，個別差分にない形になることがあります．候補に入る内容はこちらで確認してください．",
    )
    combined_frame = ttk.Frame(merged)
    combined_frame.pack(fill="both", expand=True)
    combined = ui.text_box(
        combined_frame, readonly=True, mono=True, height=10, wrap="none", scroll="yx", padx=10, pady=8
    )
    combined.pack(side="left", fill="both", expand=True)
    configure_diff_tags(combined)
    body.add(pane, weight=1)

    selected = {}
    vetoed = set(vetoed)
    for edit in change.edits:
        details.mark_set(f"edit{edit.number}", "end-1c")
        details.mark_gravity(f"edit{edit.number}", "left")
        kind = "新規ファイル" if edit.added else "変更"
        details.insert("end", f"変更 {edit.number}　{edit.file}（{kind}）\n", "heading")
        if edit.problem:
            details.insert("end", f"適用できません　{edit.problem}\n", "remove")
        if edit.hidden_removed:
            details.insert(
                "end",
                f"共有時に伏せた値を {edit.hidden_removed} 箇所削除します"
                + (f"（うち認証情報 {edit.secrets_removed} 箇所）" if edit.secrets_removed else "")
                + "\n",
                "remove" if edit.secrets_removed else "note",
            )
        for value_label, value in edit.substitutions:
            details.insert("end", f"仮名を原本の値に置換　{value_label} → {value}\n", "note")
        for line in change.preview(edit):
            details.insert("end", line + "\n", diff_line_tag(line))
        details.insert("end", "\n")
        blocked = edit.number in vetoed
        if blocked:
            details.insert("end", "却下済み（管理画面で解除するまで再依頼不可）\n", "remove")
        selected[edit.number] = tk.BooleanVar(root, value=not edit.problem and not blocked)
        # One hit target: the name toggles the edit and shows its diff. An edit that cannot apply
        # stays clickable for viewing, but its selection never changes.
        tag = "却下済み" if blocked else "適用不可" if edit.problem else "新規" if edit.added else ""
        label_text = f"変更 {edit.number}　{edit.file}" + (f"（{tag}）" if tag else "")
        box = ttk.Checkbutton(
            choices.inner,
            variable=selected[edit.number],
            text=label_text,
            style="Wrap.TCheckbutton",
            state="disabled" if blocked else "normal",
            command=lambda e=edit: show_edit(e),
        )
        box.pack(anchor="w", fill="x", pady=2)
        notes = []
        if blocked:
            notes.append("管理画面で解除するまで再依頼できません．")
        elif edit.problem:
            notes.append(edit.problem)
        if edit.hidden_removed:
            notes.append(f"共有時に伏せた値を {edit.hidden_removed} 箇所削除します．")
        if edit.substitutions:
            notes.append("仮名を原本の値に戻します（詳細は右の差分を確認）．")
        if notes:
            ui.tooltip(box, "\n".join(notes))
    details.configure(state="disabled")
    initial_selection = frozenset(number for number, var in selected.items() if var.get())

    def chosen():
        return {number for number, var in selected.items() if var.get()}

    def show_edit(edit):
        if edit.problem:
            selected[edit.number].set(False)
        details.see(f"edit{edit.number}")
        refresh()

    def refresh():
        """Compose the selection at once: a refusal shows here, not after the person asks to export."""
        numbers = chosen()
        details.tag_remove("excluded", "1.0", "end")
        marks = [f"edit{edit.number}" for edit in change.edits] + ["end"]
        for edit, start, end in zip(change.edits, marks, marks[1:]):
            if edit.number not in numbers:
                details.tag_add("excluded", start, end)
        apply_button.configure(state="disabled")
        reject_button.configure(state="normal" if numbers and on_reject is not None else "disabled")
        change.composed = None
        encoding_info.clear()
        merged.pack_forget()
        if not numbers:
            status.set("候補に含める変更を選んでください．")
            return
        try:
            changed = change.compose(numbers)
        except ReviewError as exc:
            status.set(f"出力できません：{exc}")
            return
        shared_files = {
            name
            for name, count in Counter(edit.file for edit in change.edits if edit.number in numbers).items()
            if count > 1
        }
        if shared_files:
            combined.configure(state="normal")
            combined.delete("1.0", "end")
            for line in changed.lines(change.raw, shared_files):
                combined.insert("end", line + "\n", diff_line_tag(line, heading=True))
            combined.configure(state="disabled")
            merged.pack(side="bottom", fill="both", expand=True, pady=(8, 0), before=details_frame)
        for name, data in changed.files:
            before = change.raw.get(name)
            after_enc = encoding_label(data)
            if before is None:
                encoding_info[name] = f"{name}（新規）：{after_enc}"
            else:
                before_enc = encoding_label(before)
                encoding_info[name] = (
                    f"{name}：{after_enc}" if before_enc == after_enc else f"{name}：{before_enc} → {after_enc}"
                )
        files = "，".join(name for name, _data in changed.files)
        status.set(f"選択 {len(numbers)} / {len(change.edits)} 件：{files}")
        apply_button.configure(state="normal")

    def submit():
        changed, numbers = change.composed, chosen()
        if changed is None or changed.selection != tuple(sorted(n - 1 for n in numbers)):
            status.set("選択が変わったため出力しませんでした．差分を確認し直してください．")
            return
        if not feedback.commit():
            return
        apply_button.configure(state="disabled")
        status.set("候補を出力中…")
        root.update_idletasks()
        finish(on_export(changed, len(numbers)))
        folder = getattr(change, "exported_folder", None)
        if folder is not None:
            files = dict(changed.files)
            copy_row = ttk.Frame(frame, padding=(0, 6))
            copy_row.pack(fill="x")
            first_file = next(iter(files))
            selected_file = tk.StringVar(root, value=first_file)
            if len(files) == 1:
                ttk.Label(copy_row, text=first_file, style="Strong.TLabel").pack(side="left")
            else:
                ttk.Combobox(copy_row, textvariable=selected_file, values=list(files), state="readonly", width=28).pack(
                    side="left"
                )

            def copy_candidate():
                path = selected_file.get()
                try:
                    text = files[path].decode("utf-8-sig")
                except UnicodeError:
                    copy_status.configure(text="コピーできませんでした．保存先の候補を開いてください．")
                    return
                if ui.copy_text(root, text):
                    copy_status.configure(text=f"{path} をコピーしました．Apps Scriptに貼り付けてください．")
                else:
                    copy_status.configure(text="コピーできませんでした．保存先の候補を開いてください．")

            ttk.Button(copy_row, text="コードをコピー", command=copy_candidate).pack(side="left", padx=8)
            copy_status = ttk.Label(frame, style="Hint.TLabel")
            copy_status.pack(anchor="w")
            ui.wrap_to(copy_status, frame)
            try:
                share.open_folder(folder)
            except OSError:
                status.set(status.get() + "\nフォルダを開けませんでした．上の保存先を開いてください．")

    def confirm_close(*, feedback_sent=False):
        if getattr(shell, "committed", False):
            return True
        texts = feedback.pending_texts()
        items = gas_change_unsaved_items(
            initial_selection,
            chosen(),
            vetoed=vetoed,
            feedback_texts=texts,
            feedback_sent=feedback_sent,
        )
        consequence = ""
        if feedback_sent:
            consequence = (
                "候補は出力せず，AIへのメッセージは送信されます．"
                if texts
                else "候補を出力せずに閉じます．再送時はまた確認します．"
            )
        return task_shell.confirm_discard(root, items, title="入力を破棄", consequence=consequence)

    def cancel():
        if getattr(shell, "committed", False) or getattr(shell, "_cancelling", False):
            return
        shell._cancelling = True
        try:
            if not confirm_close(feedback_sent=True):
                return
            if not feedback.commit():
                return
            root.destroy()
        finally:
            shell._cancelling = False

    def reject_selected():
        numbers = sorted(chosen())
        if not numbers or on_reject is None:
            return
        labels = "，".join(str(number) for number in numbers)
        if not messagebox.askyesno(
            "変更案を却下",
            f"変更 {labels} を却下しますか？\n管理画面で解除するまで再依頼できません．",
            parent=root,
            default="no",
        ):
            return
        try:
            on_reject(numbers)
        except (sqlite3.Error, ValueError) as exc:
            access.record_error(exc)
            messagebox.showerror("却下できませんでした", "履歴の記録を確認してください．", parent=root)
            return
        vetoed.update(numbers)
        for number in numbers:
            selected[number].set(False)
        # Disable the corresponding controls while preserving original IDs.
        for child in choices.inner.winfo_children():
            if any(child.cget("text").startswith(f"変更 {number}　") for number in numbers):
                child.configure(state="disabled")
        refresh()

    def close_confirmed():
        feedback.clear()
        root.destroy()

    buttons = review_frame.decisions(
        layout,
        on_decline=cancel,
        on_reject=reject_selected,
        on_execute=submit,
        execute_label="候補を出力",
        reject_effect="管理画面で解除するまで出力しません．",
    )
    decline, reject_button, apply_button = buttons["decline"], buttons["reject"], buttons["execute"]
    reject_button.configure(state="disabled")
    ui.tooltip(reject_button, "選択した変更を却下します（管理画面で解除するまで出力しません）．")
    ui.tooltip(
        apply_button,
        lambda: (
            "選んだ変更を非公開フォルダへ候補出力します（原本・共有版は未変更）．"
            + (f"\n{encoding_tooltip()}" if encoding_info else "")
        ),
    )
    root.after_idle(refresh)  # as a Tk callback, so an unexpected error reaches failed()
    shell.bind_window(close_confirmed, before_cancel=lambda: confirm_close(feedback_sent=False))
    try:
        shell.wait()
    finally:
        shell.destroy()


def _candidate_effect(root, candidate_id, expected_digest):
    """After a failed placement call, distinguish absent, matching and unverifiable output."""
    try:
        final = projects.direct(share.private_root(root, create=False) / "candidates" / candidate_id)
        try:
            final.lstat()
        except FileNotFoundError:
            return "none"
        if _candidate_tree_digest(final) == expected_digest:
            return "exported"
    except Exception as exc:
        access.record_error(exc)
    return "unknown"


def process(store, plan, project, *, retry=False):
    """Verify, review the final diff, export a private candidate and record the result."""
    total = len(plan.edits)
    if project is None:
        return outcome.Outcome(
            "invalid",
            "GASの変更案は案件の changes/ に保存してください．",
            reason="request_invalid",
            stage="admission",
            proposed_count=total,
        )
    if not plan.manifest:
        return outcome.Outcome(
            "invalid",
            "GASの変更案には，共有記録と照合した版のマニフェストが必要です．",
            reason="request_invalid",
            stage="admission",
            proposed_count=total,
        )
    try:
        root = projects.project(project)
        pseudonyms = cell_exports.project_pseudonyms(root, create=False)
        sid = share.spreadsheet_of(root, plan.gas, pseudonyms)
    except OSError, ValueError:
        return outcome.Outcome(
            "invalid",
            "共有元を特定できません．",
            reason="gas_release_mismatch",
            stage="admission",
            proposed_count=total,
        )
    try:
        # Read-only resolution, before the proposal is claimed: an unshared source is
        # refused here without creating a folder or a registration row.
        source_folder = share.existing_folder(root, sid, standalone=plan.gas if not sid else STANDALONE)
        source_id = gas_records.gas_source_id(root, sid, source_folder, register=False)
    except (OSError, ValueError) as exc:
        return outcome.Outcome(
            "invalid",
            "共有元を特定できません．",
            reason=getattr(exc, "reason", "gas_release_mismatch"),
            stage="admission",
            proposed_count=total,
        )
    book = sid or f"gas-standalone:{source_id}"
    retry = retry or store._only_declined(plan)
    digest = store.claim_retry(plan, book) if retry else store.claim(plan, book)
    if not digest:
        return store.duplicate(plan, retry=retry, book=book)
    attempt_id = store.attempt_for(digest)
    selected, terminal = 0, None
    vetoed_numbers = set()
    stage = "admission"

    def result(status, message, reason=None, *, at=None):
        nonlocal terminal
        if reason:
            at = at or stage
            store.set_attempt_reason(attempt_id, reason, at)
        if status == "declined" and 0 < len(vetoed_numbers) < total:
            status = "mixed"
        terminal = outcome.Outcome(
            status,
            message,
            selected_count=selected,
            unselected_count=total - selected,
            proposed_count=total,
            attempt_id=attempt_id,
            backend="gas",
            reason=reason,
            stage=at,
            denied_ops=sorted(vetoed_numbers) or None,
        )
        return terminal

    def stopped(label, reason, message="候補出力前に停止しました．"):
        if store.close_attempt(digest, attempt_id, label, "ABORTED_PRE_SEND"):
            return result("rejected", message, reason)
        return result("rejected", message + " 履歴を確認してください．", reason, at="reconcile")

    def check_policy():
        if sid and store.mode(sid, "gas_edit") == "禁止":
            raise ReviewError("GASの変更は許可されていません．", reason="forbidden")

    def on_export(changed, selected_count):
        nonlocal selected, stage
        if terminal is not None:
            return terminal.message
        stage = "revalidate"
        candidate_id = secrets.token_hex(16)
        intent_started = exporting = placed = False

        def acknowledge():
            nonlocal placed
            placed = True

        try:
            if (
                changed is not change.composed
                or type(selected_count) is not int
                or not 0 < selected_count <= total
                or selected_count != len(changed.selection)
            ):
                raise ReviewError("最終確認した内容と選択が一致しません．", reason="selection_changed")
            selected = selected_count
            if not store.update_attempt_selection(
                attempt_id, selected, total - selected
            ) or not store.transition_attempt(attempt_id, "REVIEW", "READY"):
                raise ReviewError("依頼の選択件数を確定できません．", reason="history_db")
            check_policy()
            change.recheck_reproduction()
            artifact_data, candidate_digest = change.candidate_artifact(changed, candidate_id)
            stage = "history"
            intent_started = True
            store.create_gas_candidate_intent(
                attempt_id,
                digest,
                candidate_id,
                candidate_digest,
                change.release_id,
                selected,
                total - selected,
                check_veto=lambda: _check_gas_vetoes(store, book, plan.edits, changed.selection),
            )
            stage = "publish"
            exporting = True
            change.export_candidate(
                changed,
                candidate_id,
                candidate_digest,
                on_placed=acknowledge,
                artifact=(artifact_data, candidate_digest),
            )
            placed = True
            stage = "reconcile"
            store.finish_gas_candidate_intent(attempt_id, digest)
        except Exception as exc:
            if isinstance(exc, ReviewError):
                reason = exc.reason
                try:
                    vetoed_numbers.update(store.gas_vetoes(book, plan.edits))
                except Exception as veto_error:
                    access.record_error(veto_error)
            else:
                access.record_error(exc)
                reason = outcome.reason_for(exc)
            effect = (
                "exported"
                if placed
                else (_candidate_effect(root, candidate_id, candidate_digest) if exporting else "none")
            )
            if effect == "exported":
                closed = store.close_attempt(digest, attempt_id, "候補出力済み・履歴未確定", "HISTORY_PENDING")
                note = "" if closed else "履歴状態の更新にも失敗しました．"
                return result(
                    "exported_unrecorded",
                    f"候補は配置されましたが，照合または履歴の確認に失敗しました．{note}再出力せず履歴を確認してください．",
                    reason,
                    at="reconcile",
                ).message
            if effect == "unknown":
                closed = store.close_attempt(digest, attempt_id, "結果未確認", "UNKNOWN")
                note = "" if closed else "履歴状態の更新にも失敗しました（送信中の記録が残っています）．"
                return result(
                    "unknown",
                    f"候補の配置状態を照合できません．{note}再出力せず履歴を確認してください．",
                    reason,
                    at="reconcile",
                ).message
            # A failed intent commit can leave a durable INTENT even before export.
            # Abort only after excluding placement; otherwise leave it unresolved.
            if intent_started:
                try:
                    intent = store.gas_candidate_intent(attempt_id)
                    if intent is not None:
                        if intent[0] != candidate_id or not store.abort_gas_candidate_intent(attempt_id, digest):
                            raise sqlite3.DatabaseError("候補出力の記録を照合できません．")
                        result("rejected", "候補出力前に停止しました．", reason)
                except Exception as record_exc:
                    access.record_error(record_exc)
                    result(
                        "rejected",
                        "候補出力前に停止しました．再実行せず履歴を確認してください．",
                        reason,
                        at="reconcile",
                    )
            if terminal is None:
                stopped("候補出力前に拒否" if isinstance(exc, ReviewError) else "候補出力前に停止", reason)
            # The executor's window may show more than the terminal message sent to the AI.
            return terminal.message + " " + outcome.REASONS[reason]
        result("gas_candidate_exported", "非公開候補を出力しました．原本への取り込みと共有は別操作です．")
        # Shown and opened only in the executor's window: the path is private to this side.
        change.exported_folder = share.private_root(root, create=False) / "candidates" / candidate_id
        return f"非公開候補を出力しました．原本への取り込みと共有は別の操作です．\n保存先　{change.exported_folder}"

    def on_failure():
        if terminal is None:
            stopped("候補出力前に停止", "review_ui")

    try:
        check_policy()
        stage = "prepare"
        if not store.transition_attempt(attempt_id, "PREPARED", "REVIEW"):
            raise ReviewError("依頼の状態を確認できません．", reason="history_db")
        change = Change(store, root, plan, pseudonyms, source=(sid, source_folder, source_id))
        vetoed_numbers.update(store.gas_vetoes(book, plan.edits))
        if len(vetoed_numbers) == total:
            return stopped("却下済みの変更", "vetoed", "却下済みの変更は再依頼できません．")
        change.vetoed = vetoed_numbers
        stage = "review"

        def reject_edits(numbers):
            store.reject_gas_edits(book, plan.edits, numbers)
            vetoed_numbers.update(numbers)

        change.on_reject = reject_edits
        review(change, on_export, on_failure)
    except Exception as exc:
        if not isinstance(exc, ReviewError):
            access.record_error(exc)
        if terminal is not None:
            return terminal  # A later window error cannot undo an observed placement.
        if isinstance(exc, ReviewError):
            label = "禁止" if stage == "admission" and exc.reason == "forbidden" else "候補出力前に拒否"
            message = "候補出力前に停止しました．"
            if stage == "prepare" and exc.reason in ("request_invalid", "gas_patch_mismatch"):
                message += str(exc)
            return stopped(label, exc.reason, message)
        return stopped("候補出力前に停止", outcome.reason_for(exc))
    if terminal is not None:
        return terminal
    if vetoed_numbers:
        partial = len(vetoed_numbers) < total
        label = "一部却下" if partial else "却下"
        if not store.close_attempt(digest, attempt_id, label, "DECLINED"):
            return result("declined", "却下しましたが，履歴を確認してください．", "history_db", at="reconcile")
        message = (
            "一部の変更を却下し，残りは出力せずに終了しました．原本と共有済み内容は変更していません．"
            if partial
            else "却下しました．原本と共有済み内容は変更していません．"
        )
        return result("declined", message, "vetoed")
    if not store.close_attempt(digest, attempt_id, "見送り", "DECLINED"):
        return result("declined", "見送りました．履歴を確認してください．", "history_db", at="reconcile")
    return result("declined", "見送りました．原本と共有済み内容は変更していません．")
