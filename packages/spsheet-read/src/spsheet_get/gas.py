"""Apps Script sources: a private drop folder per project and spreadsheet, review, and the shared copy.

The drop folder lives under the executor home (access.home()/sources), protected by the hook.
The person places the files there; spsheet links the folder to its spreadsheet when it creates it.
Processing happens in memory, and only what the person confirmed is written to the project's
sources/ folder, under the spreadsheet's project label. Nothing here contacts Google.
"""

from __future__ import annotations

import bisect
import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from spsheet_core import access, json_bytes, outcome, projects

from . import gas_records, gas_redact, redact

STANDALONE = "独立型スクリプト"
STANDALONE_NAME = re.compile(r"[^\W_][\w・ー-]{0,39}")
SOURCE_SUFFIXES = (".gs", ".js", ".html", ".htm")
MANIFEST = "appsscript.json"
MAX_FILES = 200
MAX_DEPTH = 3
# Set by a person in the receiver's environment only: the one account (Windows) or
# group (POSIX) that may read a shared release in separated mode. Unset keeps the
# release owner-only; an empty or unresolvable value stops sharing.
GAS_READER_ENV = "SPSHEET_GAS_READER"
_READER_MESSAGE = "GAS共有の読み取りアカウントの設定（SPSHEET_GAS_READER）を確認してください．"
# Non-secret format identifier in the public manifest: that the exact set of spreadsheets
# shown in detail was recorded for this release in the executor's private record. The set
# itself (raw spreadsheet IDs) is never written to the shared tree. The constant lives with
# the record judgment in gas_records; this alias keeps the share-side name.
REVEALED_BOOKS_FORMAT = gas_records.REVEALED_BOOKS_FORMAT


def _is_link(path):
    return path.is_symlink() or path.is_junction()


MARKERS = {
    "〈秘密〉": "認証情報と判断して伏せた値．渡す範囲によらず常に伏せる",
    "〈文字列_…〉": "伏せた文字列．同じ値は同じ表記",
    "〈テキスト_…〉": "伏せたHTMLの本文",
    "〈未解決シート_…〉": "どのスプレッドシートのタブか確定できなかったタブ名",
    "〈未解決名前付き範囲_…〉": "どのスプレッドシートのものか確定できなかった名前付き範囲",
    "〈ファイルID_…〉・〈スクリプトID_…〉": "スプレッドシート以外のファイルやライブラリのID",
    "〈正規表現_…〉・〈コメント〉・〈パス〉・〈クエリ〉": "伏せた正規表現，コメント，URLのパスとクエリ",
    "〈不明〉": "解析できなかった字句",
    "<spreadsheet-…>・シート_…・名前付き範囲_…": "シート名や文字を伏せる構造と共通の仮名．同じ仮名は同じ対象を指す",
}
LIMITS = [
    "伏せた後のソースは実行用ではない．JavaScriptの行番号は原本に対応する．",
    "参照先の解決は，SpreadsheetApp.getActiveSpreadsheet()，openById()，openByUrl() と，一度だけ代入される定数に限る．",
    "文字列の生成や外部データから組み立てた値は検出できない場合がある．構文を解析できないファイルは共有しない．",
    "関数名・変数名・プロパティ名は原本のまま残る．",
]


@dataclass
class Bundle:
    spreadsheet_id: str | None
    title: str
    folder: Path
    disclosure: str
    label: str
    results: list
    skipped: list
    revealed: frozenset = frozenset()  # spreadsheets whose names and IDs are shown in detail
    originals: dict | None = None  # SHA-256 of each original read, kept by the executor only
    referenced: frozenset = frozenset()  # every spreadsheet a reference resolved to, executor only

    @property
    def shared(self):
        return [r for r in self.results if r.text is not None]

    def disclosed_books(self):
        """The spreadsheets actually shown in detail in the files being shared.

        A book revealed only in a file the person excluded is not disclosed, so the set is the
        union over the shared results (plus the bound book, whose ID the manifest itself shows
        in full), not the whole preview's revealed set.
        """
        books = set()
        for result in self.shared:
            books.update(result.revealed)
        if self.spreadsheet_id and self.spreadsheet_id in self.revealed:
            books.add(self.spreadsheet_id)
        return frozenset(books)

    def manifest(self, pseudonyms):
        shared = self.shared
        counts = Counter()
        for result in shared:
            counts.update(result.counts)
        spreadsheet = None
        if self.spreadsheet_id:
            spreadsheet = (
                self.spreadsheet_id
                if self.spreadsheet_id in self.revealed
                else pseudonyms.spreadsheet(self.spreadsheet_id)
            )
        return {
            "format": "spsheet-gas-v1",
            "shared_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "disclosure": self.disclosure,
            # Only a format identifier: the exact set shown in detail is recorded in the
            # executor's private record for this release (see publish), never in the shared
            # tree, so a later candidate reproduces this share without asking any current
            # setting and without widening it.
            "revealed_books_format": REVEALED_BOOKS_FORMAT,
            "binding": "container" if self.spreadsheet_id else "standalone",
            "spreadsheet": spreadsheet,
            # Every shared file with its digest: a missing or altered file is evident to the reader.
            "files": [
                {
                    "name": r.name,
                    "status": "shared",
                    "sha256": hashlib.sha256(r.text.encode("utf-8")).hexdigest(),
                    "hidden": {k: v for k, v in r.counts.items() if v},
                }
                for r in shared
            ],
            # Names of files spsheet does not process stay with the person: they need not be code.
            "skipped_files": len(self.skipped) + len(self.results) - len(shared),
            "hidden": counts,
            "references": [ref for r in shared for ref in r.references],
            "markers": MARKERS,
            "limits": LIMITS,
        }


def private_open(path):
    return open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))


def write_private(root, relative_name, body):
    """Create one new file under a checked private tree; never replace an existing entry."""
    *parents, filename = relative_name.split("/")
    for part in parents:
        root = projects.direct(root / projects.component(part))
        root.mkdir(mode=0o700, exist_ok=True)
    with private_open(projects.direct(root / projects.component(filename))) as out:
        projects.write_synced(out, body)


def private_root(project, *, create=True) -> Path:
    if create:
        gas_records._home()  # the registry used to create the home as a side effect
    home = projects.direct(access.home())
    return projects.direct(projects.direct(home / "sources") / gas_records.gas_project_id(project, create=create))


def _drop_gas_folder(project, folder):
    expected = projects.direct(private_root(project) / projects.component(Path(folder).name))
    if not Path(folder).samefile(expected):
        raise ValueError("GAS配置フォルダが変わりました．")
    gas = projects.direct(expected / "gas")
    gas.mkdir(mode=0o700, exist_ok=True)
    return gas


def _drop_target(destination, name):
    parts = Path(name).parts
    if not parts:
        raise ValueError("GASファイル名を確認してください．")
    target = destination
    for part in parts:
        target = projects.direct(target / projects.component(part))
    return target


def _metadata(folder):
    try:
        data = json.loads(projects.direct(folder / "spreadsheet.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except OSError, ValueError:
        return {}


def metadata(folder):
    """The drop folder's spreadsheet record; the public name for candidate-side title lookups."""
    return _metadata(folder)


def _bound_folders(root):
    for child in sorted(root.iterdir()) if root.is_dir() else ():
        if _is_link(child) or not child.is_dir():
            continue
        sid = _metadata(child).get("spreadsheet_id")
        if isinstance(sid, str):
            yield child, sid


def find(root, spreadsheet_id):
    return next((child for child, sid in _bound_folders(root) if sid == spreadsheet_id), None)


def standalone_label(name=None):
    """Drop folder and shared label of a standalone script. The unnamed one keeps its original place."""
    if name is None:
        return STANDALONE
    # Preserve existing labels, but refuse aliases such as ① → 1 and ß → ss.
    width_folded = "".join(
        unicodedata.normalize("NFKC", c) if unicodedata.decomposition(c).startswith(("<wide>", "<narrow>")) else c
        for c in name
    )
    normalized = unicodedata.normalize("NFKC", name)
    name = normalized.casefold()
    if unicodedata.normalize("NFC", width_folded) != normalized or len(name) != len(normalized):
        raise ValueError("独立型スクリプトの名前に丸数字などの互換文字や複数文字に展開される文字は使えません．")
    if not STANDALONE_NAME.fullmatch(name):
        raise ValueError(
            "独立型スクリプトの名前は，文字か数字で始まる40文字以内（文字，数字，_，-，・，ー）にしてください．"
        )
    return projects.component(f"{STANDALONE}-{name}")


def is_standalone(label):
    if label == STANDALONE:
        return True
    if not isinstance(label, str) or not label.startswith(STANDALONE + "-"):
        return False
    try:
        return standalone_label(label[len(STANDALONE) + 1 :]) == label
    except ValueError:
        return False


def spreadsheet_of(project, label, pseudonyms):
    """The spreadsheet ID behind a shared folder's label; None for a standalone folder.

    A lookup only: it never registers the project or creates a folder."""
    if is_standalone(label):
        return None
    try:
        root = private_root(project, create=False)
    except ValueError:
        raise ValueError("共有元のスプレッドシートを特定できません．") from None
    for _, sid in _bound_folders(root):
        if redact.book_label_folder_name(pseudonyms.spreadsheet(sid)) == label:
            return sid
    raise ValueError("共有元のスプレッドシートを特定できません．")


def folder_name(title, spreadsheet_id):
    clean = re.sub(r"[^\w ・（）()「」【】、。.-]", "_", title or "")[:40].strip(" ._-")
    for name in (f"{clean}（{spreadsheet_id[:6]}）", f"スプレッドシート（{spreadsheet_id[:6]}）"):
        try:
            return projects.component(name)
        except ValueError:
            continue
    return f"spreadsheet-{spreadsheet_id[:6]}"


def ensure_folder(project, spreadsheet_id=None, title=None, *, standalone=STANDALONE) -> Path:
    """The person's drop folder. Created once per spreadsheet and found again by its ID, not its name."""
    root = private_root(project)
    root.parent.mkdir(mode=0o700, exist_ok=True)
    root.mkdir(mode=0o700, exist_ok=True)
    projects.direct(root / STANDALONE).mkdir(mode=0o700, exist_ok=True)
    projects.direct(root / STANDALONE / "gas").mkdir(mode=0o700, exist_ok=True)
    if spreadsheet_id is None:
        if not is_standalone(standalone):
            raise ValueError("独立型スクリプトの名前を確認してください．")
        folder = projects.direct(root / standalone)
        folder.mkdir(mode=0o700, exist_ok=True)
        projects.direct(folder / "gas").mkdir(mode=0o700, exist_ok=True)
        gas_records.gas_source_id(project, None, folder)
        return folder
    existing = find(root, spreadsheet_id)
    if existing is not None:
        gas_records.gas_source_id(project, spreadsheet_id, existing)
        return existing
    base = folder_name(title, spreadsheet_id)
    folder = projects.fresh_path(root / base, exists=lambda path: path.exists(), before_suffix=False)
    folder.mkdir(mode=0o700)
    (folder / "gas").mkdir(mode=0o700)
    with private_open(folder / "spreadsheet.json") as out:
        out.write(json_bytes({"spreadsheet_id": spreadsheet_id, "title": title or ""}, indent=2))
    gas_records.gas_source_id(project, spreadsheet_id, folder)
    return folder


def existing_folder(project, spreadsheet_id=None, *, standalone=STANDALONE) -> Path:
    """The existing drop folder for a spreadsheet or standalone label, resolved read-only.

    Candidate verification uses this instead of ensure_folder: a proposal against a source
    that was never shared must not create the folder or register the source. Creating and
    registering stay with sharing (prepare/ensure_folder), which the confirmed review runs.
    """
    root = private_root(project, create=False)
    if spreadsheet_id is None:
        if not is_standalone(standalone):
            raise ValueError("独立型スクリプトの名前を確認してください．")
        folder = projects.direct(root / standalone)
        if _is_link(folder) or not folder.is_dir():
            raise ValueError("共有元の配置フォルダがありません．")
        return folder
    folder = find(root, spreadsheet_id)
    if folder is None:
        raise ValueError("共有元の配置フォルダがありません．")
    return folder


def read_sources(folder):
    """{relative name: text} for the files spsheet processes, (name, reason) for the rest, and {name: bytes}."""
    files, skipped, raw = {}, [], {}
    gas = projects.direct(folder / "gas")
    if not gas.is_dir():
        return files, skipped, raw

    def candidates(directory, depth):
        for path in sorted(directory.iterdir()):
            if _is_link(path):
                skipped.append((path.relative_to(gas).as_posix(), "リンクは読みません．"))
            elif path.is_dir():
                if depth < MAX_DEPTH:
                    yield from candidates(path, depth + 1)
                else:
                    skipped.append((path.relative_to(gas).as_posix(), "フォルダが深すぎます．"))
            elif path.is_file():
                yield path

    for path in candidates(gas, 1):
        name = path.relative_to(gas).as_posix()
        if path.name == ".clasp.json":
            skipped.append((name, "claspの設定ファイルは共有しません．"))
            continue
        if not (path.suffix.lower() in SOURCE_SUFFIXES or path.name == MANIFEST):
            skipped.append((name, "対象外のファイルです．"))
            continue
        name_parts = path.relative_to(gas).parts
        try:
            for part in name_parts:
                projects.component(part)
        except ValueError:
            skipped.append((name, "使えない文字を含むファイル名です．"))
            continue
        if len(files) >= MAX_FILES:
            skipped.append((name, "ファイル数が上限を超えています．"))
            continue
        try:
            with path.open("rb") as source:
                data = source.read(gas_redact.LIMIT + 1)
        except OSError:
            skipped.append((name, "読み込めません．"))
            continue
        if len(data) > gas_redact.LIMIT:
            skipped.append((name, "大きすぎます．"))
            continue
        try:
            remainder = data.replace(b"\r\n", b"")
            if b"\r" in remainder or (b"\r\n" in data and b"\n" in remainder):
                skipped.append((name, "改行コードが混在しているか，裸のCRが含まれています．"))
                continue
            files[name] = data.decode("utf-8-sig").replace("\r\n", "\n")
            raw[name] = data
        except UnicodeDecodeError:
            skipped.append((name, "UTF-8として読めません．"))
    validate_relative_names(files)
    return files, skipped, raw


def validate_relative_names(names):
    """Reject portable-name collisions and file/directory prefix conflicts."""
    normalized = []
    for name in sorted(set(names)):
        try:
            parts = tuple(unicodedata.normalize("NFC", projects.component(part)).casefold() for part in name.split("/"))
        except ValueError:
            raise ValueError("GASの相対ファイル名を確認してください．") from None
        if any(not part for part in parts):
            raise ValueError("GASの相対ファイル名を確認してください．")
        if any(parts == prior or parts[: len(prior)] == prior or prior[: len(parts)] == parts for prior in normalized):
            raise ValueError("GASの相対ファイル名が大小文字，Unicode正規化，または親子関係で衝突しています．")
        normalized.append(parts)


def digests(raw):
    return {name: hashlib.sha256(data).hexdigest() for name, data in raw.items()}


def prepare(project, spreadsheet_id, disclosure, pseudonyms, full_books=None, *, standalone=STANDALONE) -> Bundle:
    """full_books decides, for this run only, which referenced spreadsheets may be shown in
    detail (supports `in`); every other book keeps its pseudonym."""
    folder = ensure_folder(project, spreadsheet_id, standalone=standalone)
    title = _metadata(folder).get("title", "") if spreadsheet_id else standalone
    files, skipped, raw = read_sources(folder)
    # The disclosure decision (full_books) and the revision recheck (the sink a
    # SelectedBooks may carry) meet only inside Context.reveals, the same
    # judgment candidate reproduction uses.
    context = gas_redact.Context(
        pseudonyms, disclosure, spreadsheet_id, full_books, revisions=getattr(full_books, "revisions", None)
    )
    results = gas_redact.process(files, context)
    label = redact.book_label_folder_name(pseudonyms.spreadsheet(spreadsheet_id)) if spreadsheet_id else standalone
    if spreadsheet_id and disclosure == "full":
        context.reveals(spreadsheet_id)  # the bound file's own ID in the manifest follows its limit too
    return Bundle(
        spreadsheet_id,
        title,
        folder,
        disclosure,
        label,
        results,
        skipped,
        frozenset(context.revealed),
        digests(raw),
        frozenset(context.seen),
    )


def _verify_tree(folder, digest):
    """Trust only the executor's digest. Never follow links or paths from an unchecked manifest."""
    manifest = projects.direct(folder / "manifest.json")
    if not manifest.is_file() or manifest.stat().st_nlink != 1:
        raise ValueError("共有一覧がありません．")
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("共有記録と一致しません．")
    verified = {}
    try:
        files = [(item["name"], item["sha256"]) for item in json.loads(raw)["files"] if item["status"] == "shared"]
        validate_relative_names([name for name, _ in files])
    except AttributeError, KeyError, TypeError:
        raise ValueError("共有一覧の形式が正しくありません．") from None
    files = dict(files)
    dirs = {parent.as_posix() for name in files for parent in Path(name).parents if parent != Path(".")}

    def visit(root):
        for entry in root.iterdir():
            path = projects.direct(entry)
            name = path.relative_to(folder).as_posix()
            if name == "manifest.json":
                continue
            if name in dirs and path.is_dir():
                dirs.remove(name)
                visit(path)
            elif name in files and path.is_file() and path.stat().st_nlink == 1:
                data = path.read_bytes()
                if hashlib.sha256(data).hexdigest() != files.pop(name):
                    raise ValueError("共有ファイルの内容が一致しません．")
                verified[name] = data
            else:
                raise ValueError("共有対象外の項目があります．")

    visit(folder)
    if files or dirs:
        raise ValueError("共有ファイルが不足しています．")
    return raw, verified


_WIN32_ACL_API = None


def _win32_acl_api():
    global _WIN32_ACL_API
    if _WIN32_ACL_API is not None:
        return _WIN32_ACL_API
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_security = advapi.GetNamedSecurityInfoW
    get_security.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_security.restype = wintypes.DWORD
    get_owner = advapi.GetSecurityDescriptorOwner
    get_owner.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    get_owner.restype = wintypes.BOOL
    get_dacl = advapi.GetSecurityDescriptorDacl
    get_dacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    get_dacl.restype = wintypes.BOOL
    get_acl_info = advapi.GetAclInformation
    get_acl_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
    get_acl_info.restype = wintypes.BOOL
    get_ace = advapi.GetAce
    get_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    get_ace.restype = wintypes.BOOL
    sid_to_text = advapi.ConvertSidToStringSidW
    sid_to_text.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    sid_to_text.restype = wintypes.BOOL
    open_token = advapi.OpenProcessToken
    open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    open_token.restype = wintypes.BOOL
    get_token_info = advapi.GetTokenInformation
    get_token_info.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_token_info.restype = wintypes.BOOL
    current_process = kernel.GetCurrentProcess
    current_process.argtypes = []
    current_process.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    local_free = kernel.LocalFree
    local_free.argtypes = [ctypes.c_void_p]

    class AclSizeInformation(ctypes.Structure):
        _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD), ("AclBytesFree", wintypes.DWORD)]

    class AceHeader(ctypes.Structure):
        _fields_ = [("AceType", ctypes.c_ubyte), ("AceFlags", ctypes.c_ubyte), ("AceSize", wintypes.WORD)]

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class TokenUser(ctypes.Structure):
        _fields_ = [("User", SidAndAttributes)]

    _WIN32_ACL_API = (
        wintypes,
        get_security,
        get_owner,
        get_dacl,
        get_acl_info,
        get_ace,
        sid_to_text,
        open_token,
        get_token_info,
        current_process,
        close_handle,
        local_free,
        AclSizeInformation,
        AceHeader,
        TokenUser,
    )
    return _WIN32_ACL_API


@dataclass(frozen=True)
class _GasReader:
    sid: str | None = None
    gid: int | None = None


def _windows_account_sid(name):
    """Resolve an account name to its SID string, or raise ValueError if it does not resolve."""
    from ctypes import wintypes

    domain, sep, account = name.partition("\\")
    if not sep:
        domain, account = "", name
    if not account or "\\" in account:
        raise ValueError(_READER_MESSAGE)
    system = domain if domain and domain != "." else None
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    lookup = advapi.LookupAccountNameW
    lookup.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(ctypes.c_int),
    ]
    lookup.restype = wintypes.BOOL
    convert = advapi.ConvertSidToStringSidW
    convert.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    convert.restype = wintypes.BOOL
    local_free = kernel.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    sid_size, domain_size = wintypes.DWORD(), wintypes.DWORD()
    use = ctypes.c_int()
    if lookup(system, account, None, ctypes.byref(sid_size), None, ctypes.byref(domain_size), ctypes.byref(use)):
        raise ValueError(_READER_MESSAGE)
    if ctypes.get_last_error() != 122 or not sid_size.value:  # ERROR_INSUFFICIENT_BUFFER
        raise ValueError(_READER_MESSAGE)
    sid_buffer = ctypes.create_string_buffer(sid_size.value)
    domain_buffer = ctypes.create_string_buffer(max(domain_size.value, 1) * 2)
    if not lookup(
        system,
        account,
        ctypes.cast(sid_buffer, ctypes.c_void_p),
        ctypes.byref(sid_size),
        ctypes.cast(domain_buffer, ctypes.c_void_p),
        ctypes.byref(domain_size),
        ctypes.byref(use),
    ):
        raise ValueError(_READER_MESSAGE)
    sid = wintypes.LPWSTR()
    if not convert(ctypes.cast(sid_buffer, ctypes.c_void_p), ctypes.byref(sid)):
        raise ValueError(_READER_MESSAGE)
    try:
        return sid.value
    finally:
        local_free(ctypes.cast(sid, ctypes.c_void_p))


def _gas_reader():
    """The configured shared-release reader, None when unset; ValueError when set but unusable."""
    if GAS_READER_ENV not in os.environ:
        return None
    value = os.environ[GAS_READER_ENV].strip()
    if not value or any(ord(c) < 32 for c in value):
        raise ValueError(_READER_MESSAGE)
    if os.name == "nt" and re.fullmatch(r"\*?S-\d+(?:-\d+)+", value, re.IGNORECASE):
        sid = value.lstrip("*").upper()
        return _GasReader(sid=sid)
    if any(c in '"<>|?*/:' for c in value):
        raise ValueError(_READER_MESSAGE)
    if os.name == "nt":
        if value.count("\\") > 1 or value.endswith((".", "\\")):
            raise ValueError(_READER_MESSAGE)
        return _GasReader(sid=_windows_account_sid(value))
    import grp

    try:
        group = grp.getgrnam(value)
    except KeyError:
        raise ValueError(_READER_MESSAGE) from None
    return _GasReader(gid=group.gr_gid)


def _grant_gas_reader(paths, reader, *, staged_tree=False):
    """Grant the reader read/execute only: icacls on Windows, group + modes on POSIX."""
    paths = [projects.direct(Path(path)) for path in paths]
    if os.name == "nt":
        # Only the freshly built private stage can be traversed as a whole.
        for path in paths[:1] if staged_tree else paths:
            args = ["icacls.exe", str(path), "/grant:r", f"*{reader.sid}:(RX)"]
            if staged_tree:
                args.extend(["/T", "/L"])
            try:
                result = subprocess.run(args, capture_output=True, timeout=60)
            except subprocess.TimeoutExpired as exc:
                raise OSError(_READER_MESSAGE) from exc
            if result.returncode != 0:
                raise OSError(f"icacls failed for {path}: {result.stderr.strip()}")
        return
    for path in paths:
        os.chown(path, -1, reader.gid)
        os.chmod(path, 0o750 if path.is_dir() else 0o640)


def _folded_parts(path):
    return [part.casefold() if os.name == "nt" else part for part in path.parts]


def _path_key(path):
    key = path.absolute().as_posix()
    return key.casefold() if os.name == "nt" else key


def _is_project_root(path):
    parts = _folded_parts(path)
    return len(parts) >= 2 and parts[-2] == "projects"


def _gas_shared_keys(paths):
    """Keys of the paths that belong to a shared release: sources/, its label, releases/ and below.

    A path is shared when it sits at or below a sources/<label>/releases/ chain, is one of
    that chain's ancestors passed in the same call, or matches the projects/<project>/sources
    shape. The executor's private sources/<ProjectId>/ tree (release-staging, archive,
    candidates) never matches, so the reader exception never reaches it.
    """
    keys = set()
    for path in paths:
        parts = _folded_parts(path)
        for index in range(len(parts) - 2):
            if parts[index] == "sources" and parts[index + 2] == "releases":
                keys.add(_path_key(path))
                for end in (index, index + 1, index + 2):
                    keys.add(_path_key(Path(*path.parts[: end + 1])))
                break
        if len(parts) >= 3 and parts[-3] == "projects" and parts[-1] == "sources":
            keys.add(_path_key(path))
        if len(parts) >= 4 and parts[-4] == "projects" and parts[-2] == "sources":
            keys.add(_path_key(path))
    return keys


def verify_release_acl(paths, *, read_only_parents=(), before_grant=False, staged_tree=False):
    """Require private paths, allowing read and traverse on designated Windows ancestors.

    When SPSHEET_GAS_READER is set, the shared release tree (sources/, its label,
    releases/ and the release below them) must grant that one account read/execute
    (optional on parents before grant), and the project folder's other-principal check is skipped
    because the sending user also writes there. Every other path stays owner-only.
    """
    paths = [projects.direct(Path(path)) for path in paths]
    try:
        reader = _gas_reader()
    except ValueError:
        return False
    shared = _gas_shared_keys(paths) if reader else set()
    if staged_tree:
        if not reader or paths[0].parent.name != "release-staging":
            return False
        shared = {_path_key(path) for path in paths if path.is_relative_to(paths[0])}
    if os.name != "nt":
        owner = os.geteuid()
        for path in paths:
            if not path.exists() or path.is_symlink() or not (path.is_dir() or path.is_file()):
                return False
            stat = path.stat()
            if stat.st_uid != owner:
                return False
            # root の他者許可は見ない（AI側も書くため）．内容の改ざんは _verify_tree と共有記録の照合で検出する．
            if reader and _is_project_root(path) and path.is_dir():
                continue
            if reader and _path_key(path) in shared:
                if before_grant and stat.st_mode & 0o777 == 0o700:
                    continue
                if stat.st_gid != reader.gid:
                    return False
                allowed = 0o750 if path.is_dir() else 0o640
                if stat.st_mode & 0o777 != allowed:
                    return False
                continue
            if stat.st_mode & 0o777 != (0o700 if path.is_dir() else 0o600):
                return False
        return True
    try:
        (
            wintypes,
            get_security,
            get_owner,
            get_dacl,
            get_acl_info,
            get_ace,
            sid_to_text,
            open_token,
            get_token_info,
            current_process,
            close_handle,
            local_free,
            AclSizeInformation,
            AceHeader,
            TokenUser,
        ) = _win32_acl_api()

        def require(result):
            if not result:
                raise OSError(ctypes.get_last_error())

        def sid_string(sid):
            value = wintypes.LPWSTR()
            require(sid_to_text(sid, ctypes.byref(value)))
            try:
                return value.value
            finally:
                local_free(ctypes.cast(value, ctypes.c_void_p))

        token = wintypes.HANDLE()
        require(open_token(current_process(), 0x0008, ctypes.byref(token)))
        try:
            length = wintypes.DWORD()
            get_token_info(token, 1, None, 0, ctypes.byref(length))
            if not length.value:
                raise OSError(ctypes.get_last_error())
            buf = ctypes.create_string_buffer(length.value)
            require(get_token_info(token, 1, buf, length.value, ctypes.byref(length)))
            current_sid = sid_string(ctypes.cast(buf, ctypes.POINTER(TokenUser)).contents.User.Sid)
        finally:
            close_handle(token)

        trusted = {current_sid, "S-1-5-18", "S-1-5-32-544", "S-1-3-4"}
        reader_sid = reader.sid if reader else None
        if reader_sid in trusted:
            return False
        read_execute = 0x001200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
        allow_types = {0, 5, 9, 11}  # standard, object, callback and callback-object allow ACEs
        non_allow_types = {1, 2, 3, 6, 7, 8, 10, 12, 13, 16, 17, 18, 19, 20, 21}
        for path in paths:
            if not path.exists() or path.is_symlink():
                return False
            owner_out, dacl_out, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
            status = get_security(
                str(path),
                1,
                0x00000005,
                ctypes.byref(owner_out),
                None,
                ctypes.byref(dacl_out),
                None,
                ctypes.byref(descriptor),
            )
            if status:
                return False
            try:
                owner, owner_defaulted = ctypes.c_void_p(), wintypes.BOOL()
                require(get_owner(descriptor, ctypes.byref(owner), ctypes.byref(owner_defaulted)))
                present, dacl, dacl_defaulted = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
                require(get_dacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(dacl_defaulted)))
                if sid_string(owner) != current_sid or not present.value or not dacl.value:
                    return False
                # root の他者許可は見ない（AI側も書くため）．内容の改ざんは _verify_tree と共有記録の照合で検出する．
                if reader and _is_project_root(path):
                    continue
                info = AclSizeInformation()
                needs_reader = reader_sid is not None and _path_key(path) in shared
                readable = False
                require(get_acl_info(dacl, ctypes.byref(info), ctypes.sizeof(info), 2))
                for index in range(info.AceCount):
                    ace = ctypes.c_void_p()
                    require(get_ace(dacl, index, ctypes.byref(ace)))
                    header = ctypes.cast(ace, ctypes.POINTER(AceHeader)).contents
                    if needs_reader and header.AceType in (1, 6, 10, 12):
                        return False
                    if header.AceType in non_allow_types:
                        continue
                    if header.AceType not in allow_types:
                        return False
                    sid_offset = 8
                    if header.AceType in (5, 11):
                        flags = ctypes.cast(ace.value + 8, ctypes.POINTER(wintypes.DWORD)).contents.value
                        sid_offset = 12 + (16 if flags & 1 else 0) + (16 if flags & 2 else 0)
                    sid = sid_string(ctypes.c_void_p(ace.value + sid_offset))
                    if needs_reader and sid == reader_sid:
                        mask = ctypes.cast(ace.value + 4, ctypes.POINTER(wintypes.DWORD)).contents.value
                        if mask & ~read_execute:
                            return False
                        if header.AceType == 0 and not header.AceFlags & 8 and mask == read_execute:
                            readable = True
                        continue
                    if sid not in trusted:
                        mask = ctypes.cast(ace.value + 4, ctypes.POINTER(wintypes.DWORD)).contents.value
                        if path not in read_only_parents or not path.is_dir() or mask & ~read_execute:
                            return False
                if needs_reader and not before_grant and not readable:
                    return False
            finally:
                local_free(descriptor)
        return True
    except AttributeError, OSError, TypeError, ValueError:
        return False


class VerifyFailed(ValueError):
    """A verification failure with a fixed reason code from spsheet_core.outcome.REASONS."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


def _settle_gas_history_intent(db, project_name, identity, locator, digest, *, published=True):
    """Confirm the sole pending GAS intent an already-matched release proves.

    Callers must first match the generation, receipt digest and shared tree.
    With ``published=False`` the caller has instead established that the release
    never became visible, and the attempt closes as aborted with no effect.
    Settlement only completes the ledger transaction the interrupted share
    recorded: that intent row, still PENDING under an attempt still
    unresolved, and the only intent row for this project, scope and locator.
    Anything else settles nothing, so no share evidence is inferred or created.
    Returns True when settled, False when there is nothing to settle, and None
    when the ledger could not be read or written, so the caller can retry later.
    """
    if db.in_transaction:
        return None
    state, effect, receipt = (
        ("PUBLISHED", "published", "CONFIRMED") if published else ("ABORTED_PRE_SEND", "none", "ABORTED")
    )
    try:
        outcome.validate_public_artifact_ref(dict(project=project_name, scope="gas", locator=locator, sha256=digest))
    except ValueError:
        return False
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT attempt_id,digest,state FROM publication_intents "
                "WHERE project_id=? AND scope='gas' AND locator=?",
                (identity, locator),
            ).fetchall()
            if len(rows) != 1 or rows[0][1:] != (digest, "PENDING"):
                return False
            attempt_id = rows[0][0]
            current = db.execute("SELECT state,effect FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if not (published and current == ("HISTORY_PENDING", "published")) and not (
                current is not None and current[0] == "VISIBLE_UNCONFIRMED"
            ):
                return False
            if (
                db.execute(
                    "UPDATE attempts SET state=?,effect=? "
                    "WHERE attempt_id=? AND state IN ('VISIBLE_UNCONFIRMED','HISTORY_PENDING')",
                    (state, effect, attempt_id),
                ).rowcount
                != 1
            ):
                raise sqlite3.OperationalError("stale publication attempt")
            if (
                db.execute(
                    "UPDATE publication_intents SET state=? WHERE attempt_id=? "
                    "AND project_id=? AND scope='gas' AND locator=? AND digest=? AND state='PENDING'",
                    (receipt, attempt_id, identity, locator, digest),
                ).rowcount
                != 1
            ):
                raise sqlite3.OperationalError("missing publication intent")
    except sqlite3.Error:
        return None
    return True


def _settle_gas_history(store, project, label, release_id, digest, *, published=True):
    """Best-effort completion of the history intent for one matched generation."""
    db = getattr(store, "db", None)
    if db is None:
        return False
    try:
        identity = gas_records.gas_project_id(project, create=False)
    except ValueError:
        return False
    locator = (Path("sources") / projects.component(label) / "releases" / projects.component(release_id)).as_posix()
    return _settle_gas_history_intent(db, project.name, identity, locator, digest, published=published)


def verified_contents(project, sid, pseudonyms, *, store=None, standalone=STANDALONE):
    label = redact.book_label_folder_name(pseudonyms.spreadsheet(sid)) if sid else standalone
    active = gas_records.active_gas_release(project, label)
    if active is None:
        raise VerifyFailed("共有したGASがありません．案件と実行ユーザーを確認してください．", "gas_release_missing")
    folder, expected_digest = active
    expected = projects.project(project.name).absolute() / "sources" / projects.component(label) / "releases"
    if folder.absolute().parent != expected or not folder.is_dir():
        raise VerifyFailed("共有したGASの配置が記録と一致しません．", "gas_release_mismatch")
    if not verify_release_acl((expected.parent.parent, expected.parent, expected, folder, *folder.rglob("*"))):
        raise VerifyFailed("共有したGASのアクセス制限を確認できません．管理者に確認してください．", "gas_release_acl")
    digest = gas_records.gas_receipt(folder)
    if not digest:
        raise VerifyFailed("共有記録がありません．", "gas_receipt_missing")
    if digest != expected_digest:
        raise VerifyFailed("共有したGASと共有記録が一致しません．", "gas_release_mismatch")
    raw, files = _verify_tree(folder, digest)
    if json.loads(raw).get("release_id") != folder.name:
        raise VerifyFailed("共有した版と共有記録が一致しません．", "gas_release_mismatch")
    # Registry activation can precede the main ledger commit. Offline planning
    # must not initialize or migrate the ledger when checking that commit.
    locator = folder.absolute().relative_to(project.absolute()).as_posix()
    identity = gas_records.gas_project_id(project, create=False)

    def receipts(db):
        return [
            (row_digest, state)
            for _attempt, row_digest, state in db.execute(
                "SELECT attempt_id,digest,state FROM publication_intents "
                "WHERE project_id=? AND scope='gas' AND locator=?",
                (identity, locator),
            ).fetchall()
        ]

    try:
        with access.read_history(store) as db:
            confirmed = receipts(db)
            if store is not None and confirmed != [(digest, "CONFIRMED")]:
                # A writable caller settles the one pending intent this
                # release's generation, hashes and tree already prove. The
                # read-only path writes nothing and stays refused below.
                if _settle_gas_history_intent(db, project.name, identity, locator, digest):
                    confirmed = receipts(db)
    except sqlite3.Error:
        raise VerifyFailed("GASの共有履歴を照合できません．", "history_db") from None
    if confirmed != [(digest, "CONFIRMED")]:
        raise VerifyFailed(
            "GASの共有履歴が確定していません．再共有せず管理者に照合を依頼してください．", "gas_history_unconfirmed"
        )
    return folder, raw, files


def verify(project, sid, pseudonyms):
    return verified_contents(project, sid, pseudonyms)[0]


class PublicationRejected(OSError):
    """The release stayed private and was not made visible."""

    def __init__(self, message, reason):
        super().__init__(message)
        self.reason = reason


class PublicationUncertain(OSError):
    """A generation became visible, but the active release was not confirmed."""


def _reconcile_unresolved_generations(project, label, parent, releases, archive, store=None):
    """Settle generations a failed or crashed publish left behind.

    A generation whose final folder is gone became nothing visible now:
    drop its rows and keep the private archive copy. Only a READY one was
    never recorded as visible, so only its history closes as not shared; a
    folder lost after exposure leaves the history unresolved. The history is
    settled before the rows it is judged by go away. A visible folder that
    still matches its recorded digest and the retained copy exactly is
    confirmed and activated; shared files are never deleted. Anything else
    blocks with the release named, for a person to reconcile."""
    for release_id, _path, digest, state in gas_records.unresolved_gas_generations(project, label):
        final = projects.direct(releases / projects.component(release_id))
        try:
            gone = projects.missing(final)
        except OSError:
            raise PublicationRejected(
                f"前回の共有の結果が不明な版（{release_id}）の状態を確認できません．"
                "共有先のアクセス権を確認して，もう一度実行してください．",
                "gas_release_acl",
            ) from None
        if gone:
            if (
                state == "READY"
                and _settle_gas_history(store, project, label, release_id, digest, published=False) is None
            ):
                continue  # The ledger is busy: keep the row so the next share can settle both.
            gas_records.discard_unpublished_gas_generation(project, label, release_id, state)
            continue
        try:
            raw, _files = _verify_tree(final, digest)
            if json.loads(raw).get("release_id") != release_id:
                raise ValueError("release mismatch")
            retained = archive / projects.component(release_id)
            _verify_tree(projects.direct(retained), digest)
        except Exception:
            raise PublicationRejected(
                f"前回の共有の結果が不明な版（{release_id}）があります．共有フォルダは削除していません．"
                "内容を管理者が照合してください．",
                "gas_release_mismatch",
            ) from None
        if not verify_release_acl((parent, releases, final, *final.rglob("*"))):
            raise PublicationRejected(
                f"前回の共有の結果が不明な版（{release_id}）があります．共有フォルダは削除していません．"
                "アクセス制限を管理者が照合してください．",
                "gas_release_acl",
            )
        try:
            if not gas_records.ensure_gas_receipt(final, digest):
                raise ValueError("receipt mismatch")
            if state == "READY":
                gas_records.gas_release(
                    project, label, release_id, final, digest, "VISIBLE_UNCONFIRMED", expected="READY"
                )
            gas_records.gas_release(
                project, label, release_id, final, digest, "PUBLISHED", expected="VISIBLE_UNCONFIRMED", activate=True
            )
        except ValueError, sqlite3.Error:
            raise PublicationRejected(
                f"前回の共有の結果が不明な版（{release_id}）があります．共有フォルダは削除していません．"
                "共有記録を管理者が照合してください．",
                "gas_receipt_missing",
            ) from None
        # The generation is confirmed in the registry; complete the history
        # intent the same share recorded, when a writable store was given.
        _settle_gas_history(store, project, label, release_id, digest)
    if store is not None:
        # An already-active generation whose history completion never landed
        # settles only when verified_contents would prove it: the recorded
        # placement, the ACL including sources, the receipt digest, the tree
        # and the manifest release id must all still match. This scan never
        # blocks the share being started; anything missing or contradictory
        # stays for the writable verification path in verified_contents.
        try:
            active = gas_records.active_gas_release(project, label)
            if active is not None:
                folder, active_digest = active
                expected = (
                    projects.project(project.name).absolute() / "sources" / projects.component(label) / "releases"
                )
                if folder.absolute().parent == expected and folder.is_dir():
                    receipt = gas_records.gas_receipt(folder)
                    if (
                        receipt
                        and receipt == active_digest
                        and verify_release_acl(
                            (expected.parent.parent, expected.parent, expected, folder, *folder.rglob("*"))
                        )
                    ):
                        raw, _files = _verify_tree(folder, active_digest)
                        if json.loads(raw).get("release_id") == folder.name:
                            _settle_gas_history(store, project, label, folder.name, active_digest)
        except AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error:
            pass


def publish(project, bundle, pseudonyms, *, publisher) -> Path:
    """Publish one immutable generation and switch the private active pointer last."""
    try:
        reader = _gas_reader()
    except ValueError:
        raise PublicationRejected(_READER_MESSAGE, "gas_release_acl") from None
    root = projects.project(project.name)
    base = projects.direct(root / "sources")
    base.mkdir(mode=0o700, exist_ok=True)
    parent = projects.direct(base / projects.component(bundle.label))
    parent.mkdir(mode=0o700, exist_ok=True)
    releases = projects.direct(parent / "releases")
    releases.mkdir(mode=0o700, exist_ok=True)
    if reader and not verify_release_acl((base, parent, releases)):
        if not verify_release_acl((base, parent, releases), before_grant=True):
            raise PublicationRejected(_READER_MESSAGE, "gas_release_acl")
        try:
            _grant_gas_reader((base, parent, releases), reader)
        except OSError, ValueError:
            raise PublicationRejected(_READER_MESSAGE, "gas_release_acl") from None
    private = projects.direct(private_root(project) / "release-staging")
    private.mkdir(mode=0o700, exist_ok=True)
    token = secrets.token_hex(16)
    release_id = f"rel-{token}"
    staging = projects.direct(private / token)
    final = projects.direct(releases / release_id)
    if staging.parent.stat().st_dev != releases.stat().st_dev:
        raise PublicationRejected("非公開のステージと共有先が同じボリュームではありません．", "gas_publish_volume")
    if not verify_release_acl((root, base, parent, releases, private.parent, private)):
        raise PublicationRejected("GASの共有先のアクセス制限を確認できません．", "gas_release_acl")
    archive = projects.direct(private.parent / "archive")
    archive.mkdir(mode=0o700, exist_ok=True)
    if not verify_release_acl((archive,)):
        raise PublicationRejected("共有前のGASを保管する非公開フォルダを確認してください．", "gas_release_acl")
    _reconcile_unresolved_generations(
        project, bundle.label, parent, releases, archive, store=getattr(publisher, "store", None)
    )
    may_be_visible = False
    # Only directories this attempt itself created may be cleaned up on failure;
    # a failed mkdir (e.g. a collision) must never delete a pre-existing folder.
    staging_created = retained_created = False
    retained = None
    try:
        staging.mkdir(mode=0o700)
        staging_created = True
        validate_relative_names([result.name for result in bundle.shared])
        for result in bundle.shared:
            write_private(staging, result.name, result.text.encode("utf-8"))
        manifest = dict(bundle.manifest(pseudonyms), release_id=release_id)
        raw = json_bytes(manifest, indent=2) + b"\n"
        write_private(staging, "manifest.json", raw)
        digest = hashlib.sha256(raw).hexdigest()
        _verify_tree(staging, digest)
        if not verify_release_acl((parent, releases, private, staging, *staging.rglob("*"))):
            raise PublicationRejected("共有前のGASのアクセス権を確認できません．", "gas_release_acl")
        # An independent copy survives replacement or loss of the public directory.
        retained = projects.direct(archive / release_id)
        retained.mkdir(mode=0o700)
        retained_created = True
        for name in ["manifest.json", *(r.name for r in bundle.shared)]:
            write_private(retained, name, (staging / name).read_bytes())
        if not verify_release_acl((retained, *retained.rglob("*"))):
            raise PublicationRejected("保存先のアクセス制限を確認できません．", "gas_release_acl")
        _verify_tree(retained, digest)
        if reader:
            # Grant on the stage so the release is readable the moment the rename exposes it.
            try:
                staged = (staging, *staging.rglob("*"))
                _grant_gas_reader(staged, reader, staged_tree=True)
                if not verify_release_acl(staged, staged_tree=True):
                    raise PublicationRejected(_READER_MESSAGE, "gas_release_acl")
            except OSError, ValueError:
                raise PublicationRejected(_READER_MESSAGE, "gas_release_acl") from None
        gas_records.gas_release(project, bundle.label, release_id, final, digest, "READY")
        # Record the receipt before exposure: after a crash, the generation,
        # its recorded digest and this receipt prove what was meant to become
        # visible, and the next share can confirm it without the old bundle.
        gas_records.gas_receipt(final, digest, bundle.originals, bundle.disclosed_books())

        def expose():
            nonlocal may_be_visible
            # A filesystem error may be raised *after* rename took effect.
            may_be_visible = True
            staging.rename(final)

        publisher(final, digest, expose)
        # The rename took effect: record visibility before any later check
        # can fail, so the generation state stays truthful.
        gas_records.gas_release(
            project, bundle.label, release_id, final, digest, "VISIBLE_UNCONFIRMED", expected="READY"
        )
        if not verify_release_acl((parent, releases, final, *final.rglob("*"))):
            raise PublicationUncertain(
                "GASの共有先から見える可能性があります．アクセス制限を管理者が確認してください．"
            )
        _verify_tree(final, digest)
        gas_records.gas_release(
            project, bundle.label, release_id, final, digest, "PUBLISHED", expected="VISIBLE_UNCONFIRMED", activate=True
        )
    except BaseException as exc:
        # expose() marks may_be_visible before the rename, because the rename may
        # take effect even when it raises. Once exposure has begun the outcome is
        # uncertain whatever the final generation looks like now (it may since
        # have been lost or made inaccessible), so preserve this attempt's stage
        # and archive copy for reconciliation. Only a failure before exposure
        # certainly left nothing visible, and only the directories this attempt
        # itself created are removed then.
        if may_be_visible:
            raise PublicationUncertain(
                "GASの共有先から見える可能性がありますが，共有した版の切り替えは確定していません．"
            ) from None
        if staging_created:
            shutil.rmtree(staging, ignore_errors=True)
        if retained_created:
            shutil.rmtree(retained, ignore_errors=True)
        if isinstance(exc, PublicationRejected):
            raise
        # A fence that stopped publication (a policy change) already knows why.
        reason = getattr(exc, "reason", None)
        raise PublicationRejected(
            "共有するGASの版を確定できませんでした．共有内容は切り替えていません．",
            reason if reason in outcome.REASONS else outcome.reason_for(exc),
        ) from None
    return final


def open_folder(folder):
    if sys.platform == "win32":
        os.startfile(folder)  # noqa: S606 - a local folder the person asked to open
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(folder)])


_PREVIEW_PATTERNS = (
    ("secret", re.compile(r"〈秘密〉")),
    ("warn", re.compile(r"〈(?:未解決[^〉]*|不明)〉")),
    ("pseudonym", re.compile(r"<spreadsheet-[0-9a-f]+>|(?<!未解決)(?:シート|名前付き範囲)_[0-9a-f]+")),
    (
        "redacted",
        re.compile(r"〈(?:文字列|テキスト|正規表現|ファイルID|スクリプトID|コメント|パス|クエリ|伏せ字)[^〉]*〉"),
    ),
)


_FIND_LIMIT = 1000

# Syntax colours are only display hints on the shared text; a lexing mistake never changes what is shared.
_LEXERS = {"gs": "javascript", "js": "javascript", "html": "html", "htm": "html", "json": "json"}
SYNTAX_TAGS = ("syn_comment", "syn_string", "syn_keyword", "syn_number", "syn_name", "syn_tag")
_syntax_tokens = None


def _syntax_token_map():
    """Pygments token types -> preview tags, built on first use (first match wins, so
    scriptlets (<? ?>) colour as tags, not comments). Pygments is a preview-only
    dependency: importing this module for verification or publication must not load it."""
    global _syntax_tokens
    if _syntax_tokens is None:
        from pygments.token import Comment, Keyword, Name, Number, String

        _syntax_tokens = (
            (Comment.Preproc, "syn_tag"),
            (Comment, "syn_comment"),
            (String, "syn_string"),
            (Keyword, "syn_keyword"),
            (Number, "syn_number"),
            (Name.Attribute, "syn_name"),
            (Name.Tag, "syn_tag"),
        )
    return _syntax_tokens


def syntax_spans(name, text):
    """(tag, start, end) colour spans for a disclosed .gs/.js, .html or .json body, by file extension."""
    alias = _LEXERS.get(name.lower().rsplit(".", 1)[-1])
    if alias is None:
        return []
    from pygments.lexers import get_lexer_by_name

    spans = []
    # get_tokens_unprocessed keeps offsets into the original text (get_tokens would normalise newlines and tabs).
    for start, token, value in get_lexer_by_name(alias).get_tokens_unprocessed(text):
        tag = next((tag for kind, tag in _syntax_token_map() if token in kind), None)
        if tag:
            spans.append((tag, start, start + len(value)))
    return spans


def gas_share_unsaved_items(
    *,
    bundle_present,
    choice,
    initial_choice="limited",
    excluded=(),
    shared_names=(),
    selected_books=(),
    initial_books=(),
    feedback_texts=(),
    feedback_sent=False,
):
    """Items that closing the GAS share review without sharing would lose."""
    from spsheet_core import task_shell

    selection_changed = False
    if bundle_present:
        shared = set(shared_names)
        selection_changed = (
            choice != initial_choice
            or bool(set(excluded) & shared)
            or frozenset(selected_books) != frozenset(initial_books)
        )
    return task_shell.unsaved_items(
        selection_changed=selection_changed,
        feedback_texts=feedback_texts,
        feedback_sent=feedback_sent,
    )


class _PreviewFindState:
    """Bounded highlight + unbounded sequential Enter navigation for preview text."""

    def __init__(self, *, limit=_FIND_LIMIT):
        self.limit = limit
        self.query = ""
        self.known_count = 0
        self.has_more = False
        self.total = None  # exact total once known (<= limit, or after wrapping)
        self.position = 0  # 1-based index of the current match (0 before first Enter)
        self.current_span = None  # (start, end) returned by finder
        self.wrapped = False

    def reset(self):
        self.query = ""
        self.known_count = 0
        self.has_more = False
        self.total = None
        self.position = 0
        self.current_span = None
        self.wrapped = False

    def scan(self, needle, find_from):
        """Find matches from the beginning up to *limit* (+1 probe for exact count)."""
        self.reset()
        self.query = needle
        if not needle:
            return []
        highlighted = []
        cursor = None
        while len(highlighted) < self.limit:
            span = find_from(needle, cursor)
            if span is None:
                break
            highlighted.append(span)
            cursor = span[1]
        self.known_count = len(highlighted)
        if self.known_count == self.limit:
            self.has_more = find_from(needle, cursor) is not None
        else:
            self.has_more = False
        if not self.has_more:
            self.total = self.known_count
        return highlighted

    def advance(self, needle, find_from):
        """Move to the next match after the current one, wrapping to the start at EOF."""
        self.wrapped = False
        if not needle or self.known_count == 0:
            self.current_span = None
            self.position = 0
            return None
        after = self.current_span[1] if self.current_span is not None else None
        span = find_from(needle, after)
        if span is not None:
            self.position += 1
            self.current_span = span
            return span
        # Reached the end: we now know the exact total and wrap to the first match.
        if after is not None:
            self.total = self.position
            self.has_more = False
            self.wrapped = True
        span = find_from(needle, None)
        if span is None:
            self.reset()
            self.query = needle
            return None
        self.position = 1
        self.current_span = span
        return span

    def status_text(self):
        if not self.query:
            return ""
        if self.known_count == 0:
            return "見つかりません"
        if self.total is not None:
            total_text = f"{self.total} 件"
            text = f"{self.position} / {total_text}" if self.position > 0 else total_text
        elif self.position > self.limit:
            text = f"{self.position} 件目（強調は先頭 {self.limit} 件まで）"
        elif self.position > 0:
            text = f"{self.position} / {self.limit} 件以上"
        else:
            text = f"{self.limit} 件以上"
        if self.wrapped:
            text += "（先頭に戻りました）"
        return text


def preview_body(result, included):
    """Text for one entry and whether it is disclosed: only a shared file's body is ever shown."""
    if result.text is None:
        return f"（共有しません）{result.reason}", False
    if result.name not in included:
        return "（除外）共有しないため本文は表示しません．", False
    return result.text, True


class ReviewFailed(RuntimeError):
    """The person closed a broken preview, not a successful review."""


REJECTED = "rejected"  # review(): the person rejected this read; None is a decline.


REJECT_EFFECT = "このファイルのGAS共有を，管理画面で解除するまで止めます．"


class GasReview:
    """The person checks what will be shared and confirms it. Closing the window shares nothing."""

    def __init__(
        self,
        root,
        project,
        spreadsheet_id,
        pseudonyms,
        full_books=None,
        *,
        standalone=STANDALONE,
        shell=None,
        reason=None,
    ):
        import tkinter as tk
        from tkinter import ttk

        from spsheet_core import review_style as ui

        self.root, self.project, self.spreadsheet_id = root, project, spreadsheet_id
        self.shell = shell
        self.standalone = standalone
        self.pseudonyms = pseudonyms
        if isinstance(full_books, gas_redact.SelectedBooks):
            self.books = full_books
        else:
            seeded = {spreadsheet_id} if spreadsheet_id else set()
            if isinstance(full_books, (set, frozenset, list, tuple)):
                seeded.update(full_books)
            self.books = gas_redact.SelectedBooks(seeded)
        self.full_books = self.books
        self.result = None
        self.bundle = None
        self._last_signature = None
        self.entries = []
        self.included = set()
        self.excluded = set()
        self._initial_choice = "limited"
        self._initial_books = frozenset(self.books.books)
        self._committed = False
        self._cancelling = False
        self._folder_user_toggled = False
        self._reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else ""
        from spsheet_core.feedback import Feedback

        root.title("GASソースの共有  |  spsheet")
        ui.configure(root)
        ui.fit_window(root, 1060, 680, min_width=760, min_height=500, roomy=True)

        from spsheet_core import review_frame

        outer = ttk.Frame(root, padding=(14, 8))
        outer.pack(fill="both", expand=True)
        layout = review_frame.build(outer, "AIに渡すGASソースを確認")
        frame, top_card = layout.body, layout.card
        self._header_title = layout.title_widget
        self._top_card = top_card
        self._short = False
        top_card.pack_configure(pady=(2, 4))
        top_card.configure(padding=(10, 4))
        self.summary = ttk.Label(frame, style="Hint.TLabel", wraplength=ui.px(frame, 960))
        self.summary.pack(side="bottom", anchor="w", pady=(2, 0))
        ui.wrap_to(self.summary, frame, 24)
        ui.tooltip(self.summary, "ファイル名・関数名・変数名・GASのAPI名・数値は伏せられず原本のまま残ります．")

        # A standalone script has no file to keep the rejection against.
        self.share_button = review_frame.decisions(
            layout,
            on_decline=self.cancel,
            on_reject=self.reject if spreadsheet_id else None,
            on_execute=self.share,
            execute_label="共有する",
            reject_effect=REJECT_EFFECT,
        )["execute"]
        ui.tooltip(self.share_button, "確認後に，選んだファイルで新しい版をAIに共有します．")

        # Collapsible auxiliary controls (folder path/import actions, legend, AI message)
        # live in the common capped strip so 760x500 keeps file list and code visible.
        toggle_row = ttk.Frame(layout.toggles)
        toggle_row.pack(fill="x", pady=(4, 0))
        self._folder_panel = ttk.LabelFrame(layout.options, text="配置先・取込操作", padding=(10, 6))
        self.folder = ttk.Label(self._folder_panel, style="Hint.TLabel", wraplength=ui.px(self._folder_panel, 920))
        self.folder.pack(anchor="w", pady=(0, 4))
        ui.wrap_to(self.folder, self._folder_panel, 28)
        ui.tooltip(self.folder, "ファイルを配置してこの画面に戻ると自動で再読み込みします（F5）．")
        folder_grid = ttk.Frame(self._folder_panel)
        folder_grid.pack(fill="x")
        folder_tips = {
            "ファイルを追加": "既存の同名ファイルは上書きしません．",
            "フォルダを追加": "既存の同名ファイルは上書きしません．",
            "再読み込み": "配置フォルダの変更を読み直します（F5）．",
            "パスをコピー": "配置フォルダのフルパスをコピーします．",
        }
        for idx, (text, command) in enumerate(
            (
                ("コードを貼り付け", self.paste_source),
                ("ファイルを追加", self.add_files),
                ("フォルダを追加", self.add_folder),
                ("再読み込み", self.reload),
                ("フォルダを開く", self.open),
                ("パスをコピー", self.copy_folder_path),
            )
        ):
            btn = ttk.Button(folder_grid, text=text, style="Compact.TButton", command=command)
            btn.grid(row=idx // 3, column=idx % 3, sticky="w", padx=(0, 6), pady=(0, 4 if idx < 3 else 0))
            if text in folder_tips:
                ui.tooltip(btn, folder_tips[text])
        self._legend_panel = ttk.Frame(layout.options, padding=(4, 4))
        ttk.Label(self._legend_panel, text="凡例：", style="Hint.TLabel").pack(side="left")
        legend_font = ui.named_font(self._legend_panel, ui.HINT_FONT, size=9)
        for text, bg, fg in (
            ("認証情報のため常に伏せています", ui.DANGER_BG, ui.DANGER_FG),
            ("今回の選択で伏せた文字", ui.OK_BG, ui.OK_FG),
            ("シート名の仮名（構造と同じ名前）", ui.TINT, ui.BLUE),
            ("参照先を特定できませんでした", ui.WARN_BG, ui.WARN_FG),
        ):
            tk.Label(self._legend_panel, text=f" {text} ", bg=bg, fg=fg, font=legend_font).pack(
                side="left", padx=(4, 0)
            )

        self._folder_toggle = ttk.Button(toggle_row, command=self._toggle_folder_panel)
        self._folder_toggle.pack(side="left")
        self._legend_toggle = ttk.Button(toggle_row, command=self._toggle_legend_panel)
        self._legend_toggle.pack(side="left", padx=(6, 0))
        self.feedback = Feedback(layout.options, toggle_parent=toggle_row)
        self._sync_aux_toggles()

        # Target card (1 concise line; path and actions live in the collapsible panel)
        self.target = ttk.Label(top_card, style="CardStrong.TLabel", wraplength=ui.px(top_card, 960))
        self.target.pack(anchor="w")
        ui.wrap_to(self.target, top_card, 24)

        # AI request reason directly under the target card (only when provided)
        if self._reason_text:
            reason_box, _reason_widget, _reason_toggle = review_frame.reason_block(
                frame,
                self._reason_text,
                collapsed_lines=2,
                max_lines=6,
            )
            reason_box.pack(fill="x", pady=(0, 4))

        # Disclosure level switcher: a one-time choice for this share only. It starts masked
        # and neither browsing nor declining it changes any stored setting.
        self.choice = tk.StringVar(root, value="limited")
        levels = ttk.LabelFrame(frame, text="今回共有する内容（認証情報は常に伏せます）", padding=(8, 2))
        levels.pack(fill="x", pady=(0, 4))
        for value, heading, detail, pad in (
            (
                "limited",
                "シート名や文字を伏せる（今回のみ）",
                "文字列・コメント・正規表現・HTML本文・タブ名・参照先IDを伏せます．URLはホスト名だけ残ります．",
                0,
            ),
            (
                "full",
                "シート名や文字も共有する（今回のみ）",
                "認証情報以外の文字列・コメント・対象ブックのタブ名とIDを含めます．人名などが含まれることがあります．",
                1,
            ),
        ):
            row = ttk.Frame(levels)
            row.pack(fill="x", pady=(pad, 0))
            radio = ttk.Radiobutton(
                row,
                text=heading,
                variable=self.choice,
                value=value,
                command=self._on_level_change,
            )
            radio.pack(side="left")
            ui.tooltip(radio, detail)
        self.reference_box = ttk.Frame(levels)
        self.reference_vars = {}

        # Main split view with scrollbars
        body = ttk.PanedWindow(frame, orient="horizontal")
        body.pack(fill="both", expand=True, pady=(0, 2))

        list_frame = ttk.Frame(body)
        self.files = ui.listbox(list_frame, width=24, scroll="yx")
        # Packed before the list so it sits under the list, not in a column of its own beside it.
        self.toggle_file = ttk.Button(list_frame, text="このファイルを共有しない", command=self.toggle_included)
        self.toggle_file.pack(side="bottom", fill="x", pady=(4, 0))
        ui.tooltip(self.toggle_file, "除外したファイルの名前と本文は共有されず，件数だけがAIに伝わります．")
        self.files.pack(side="left", fill="both", expand=True)
        self.files.bind("<<ListboxSelect>>", lambda _e: self.show())
        body.add(list_frame, weight=0)

        preview_frame = ttk.Frame(body)
        find_row = ttk.Frame(preview_frame)
        find_row.pack(side="top", fill="x", pady=(0, 3))
        self.selected_file_label = ttk.Label(find_row, text="", style="Strong.TLabel")
        self.selected_file_label.pack(side="left", padx=(0, 10))
        ttk.Label(find_row, text="検索", style="Hint.TLabel").pack(side="left")
        self.find_text = tk.StringVar(root)
        self.find_entry = ttk.Entry(find_row, textvariable=self.find_text, width=18)
        self.find_entry.pack(side="left", padx=(4, 6))
        ui.tooltip(
            self.find_entry,
            ui.shortcut_label(
                root,
                "大文字・小文字を区別せず文字列を検索します（{find}）．Enter で次へ進み，Esc で検索語を消します．強調は先頭1,000件までです．",
            ),
        )
        self.find_entry.bind("<Return>", lambda _e: (self.find(advance=True), "break")[1])
        # Escape in the search field clears the filter only; it must not reach
        # the window-level Escape binding that closes the whole review.
        self.find_entry.bind("<Escape>", lambda _e: (self.find_text.set(""), "break")[1])
        self.find_text.trace_add(
            "write", lambda *_: (setattr(self, "_find_at", -1), self._find_state.reset(), self.find())
        )
        self.find_status = ttk.Label(find_row, style="Hint.TLabel")
        self.find_status.pack(side="left")
        self._find_at = -1
        self._find_state = _PreviewFindState()
        self._disclosed = False
        from tkinter import font

        self._gutter_font = font.nametofont("TkFixedFont", root=root)
        self.gutter = tk.Canvas(
            preview_frame,
            width=self._gutter_font.measure("000") + 12,
            background=ui.SUBTLE,
            highlightthickness=0,
            takefocus=0,
        )
        self.gutter.pack(side="left", fill="y")
        self.preview = ui.text_box(preview_frame, readonly=True, mono=True, wrap="none", scroll="yx", padx=10, pady=8)
        bar = self.preview.cget("yscrollcommand")

        def scroll_preview(first, last):
            self.preview.tk.call(bar, first, last)
            self._draw_line_numbers()

        self.preview.configure(yscrollcommand=scroll_preview)
        self.preview.bind("<Configure>", lambda _e: self._draw_line_numbers(), add="+")
        # The gutter follows the preview; wheel over it scrolls the preview instead.
        ui.bind_wheel(self.gutter, lambda e: (self.preview.yview_scroll(ui.wheel_step(e) * 4, "units"), "break")[1])
        self.preview.pack(side="left", fill="both", expand=True)
        # Configured first so the redaction markers and search hits created later draw over them.
        for tag, colour in zip(SYNTAX_TAGS, (ui.MUTED, ui.STRING_FG, ui.FOCUS, ui.BLUE, ui.BLUE, ui.FOCUS)):
            self.preview.tag_configure(tag, foreground=colour)
        self.preview.tag_configure("secret", background=ui.DANGER_BG, foreground=ui.DANGER_FG)
        self.preview.tag_configure("warn", background=ui.WARN_BG, foreground=ui.WARN_FG)
        self.preview.tag_configure("pseudonym", background=ui.TINT, foreground=ui.BLUE)
        self.preview.tag_configure("redacted", background=ui.OK_BG, foreground=ui.OK_FG)
        self.preview.tag_configure("found", background=ui.WARN_BORDER, foreground=ui.INK)
        self.preview.tag_configure("found_current", background=ui.FOCUS, foreground=ui.PAPER)
        self.preview.tag_raise("found")
        self.preview.tag_raise("found_current")
        body.add(preview_frame, weight=1)

        from spsheet_core.task_shell import modal_child_open

        root.bind("<Escape>", lambda _e: self._escape())
        ui.bind_shortcut(
            root, "find", lambda _e: (self.find_entry.focus_set(), self.find_entry.select_range(0, "end"), "break")[2]
        )
        root.bind("<F5>", lambda _e: None if modal_child_open(root) else self.reload())
        root.bind("<FocusIn>", self._check_folder_changes, add="+")
        outer.bind("<Configure>", self._sync_compact_header, add="+")
        root.protocol("WM_DELETE_WINDOW", self.close)
        # Tk prints callback tracebacks to stderr, which the AI may read: keep only the type, in the executor's log.
        root.report_callback_exception = self.failed
        self.reload()

    def _sync_compact_header(self, event=None):
        """Hide the redundant heading at short heights so file list and code keep space."""
        from spsheet_core import review_style as ui

        try:
            height = self.root.winfo_height()
        except Exception:
            return
        if height <= 1:
            return
        short = height < ui.px(self.root, 580)
        if short == self._short:
            return
        self._short = short
        title = getattr(self, "_header_title", None)
        card = getattr(self, "_top_card", None)
        if title is None or card is None:
            return
        if short:
            if title.winfo_manager():
                title.pack_forget()
            card.pack_configure(pady=(0, 3))
        else:
            if not title.winfo_manager():
                title.pack(anchor="w", before=card)
            card.pack_configure(pady=(2, 4))

    @staticmethod
    def _iter_safe_files(root):
        """Walk root without following symlinks or Windows directory junctions."""
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            current_path = Path(current)
            dirnames[:] = sorted(d for d in dirnames if not _is_link(current_path / d))
            for name in sorted(filenames):
                candidate = current_path / name
                if candidate.is_file() and not _is_link(candidate):
                    yield candidate

    def _folder_signature(self):
        if not self.bundle:
            return None
        gas_dir = self.bundle.folder / "gas"
        if not gas_dir.is_dir():
            return ()
        sig = []
        try:
            for p in self._iter_safe_files(gas_dir):
                st = p.stat()
                sig.append((p.relative_to(gas_dir).as_posix(), st.st_size, st.st_mtime_ns))
        except OSError:
            return None
        return tuple(sig)

    def _check_folder_changes(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        sig = self._folder_signature()
        if sig is not None and sig != self._last_signature:
            self.reload()

    def _on_level_change(self):
        # One-time preview choice only: no stored setting is consulted or changed.
        self.reload()

    def _toggle_reference(self, book):
        if self.reference_vars[book].get():
            self.books.books.add(book)
        else:
            self.books.books.discard(book)
        self.reload()

    def _set_folder_panel_visible(self, visible):
        if visible:
            if not self._folder_panel.winfo_manager():
                pack_kw = {"fill": "x", "pady": (4, 2)}
                if self.feedback.frame.winfo_manager():
                    pack_kw["before"] = self.feedback.frame
                self._folder_panel.pack(**pack_kw)
        elif self._folder_panel.winfo_manager():
            self._folder_panel.pack_forget()
        self._sync_aux_toggles()

    def _toggle_folder_panel(self):
        self._folder_user_toggled = True
        self._set_folder_panel_visible(not bool(self._folder_panel.winfo_manager()))

    def _toggle_legend_panel(self):
        if self._legend_panel.winfo_manager():
            self._legend_panel.pack_forget()
        else:
            pack_kw = {"fill": "x", "pady": (2, 2)}
            if self.feedback.frame.winfo_manager():
                pack_kw["before"] = self.feedback.frame
            self._legend_panel.pack(**pack_kw)
        self._sync_aux_toggles()

    def _sync_aux_toggles(self):
        self._folder_toggle.configure(text=("− " if self._folder_panel.winfo_manager() else "＋ ") + "配置先・取込操作")
        self._legend_toggle.configure(text=("− " if self._legend_panel.winfo_manager() else "＋ ") + "凡例")

    def _show_references(self, bundle):
        """One checkbox per detected other spreadsheet, by pseudonym only.

        Detection comes from the sources already read for this preview; nothing is fetched
        to name them. The bound spreadsheet follows the radio choice above and is not listed.
        """
        import tkinter as tk
        from tkinter import ttk

        from spsheet_core import review_style as ui

        for child in self.reference_box.winfo_children():
            child.destroy()
        self.reference_vars = {}
        books = sorted((set(bundle.referenced) | set(self.books.books)) - {self.spreadsheet_id})
        if not books:
            if self.reference_box.winfo_manager():
                self.reference_box.pack_forget()
            return
        if not self.reference_box.winfo_manager():
            self.reference_box.pack(fill="x", pady=(2, 0))
        ref_label = ttk.Label(self.reference_box, style="Hint.TLabel", text="別ブック参照")
        ref_label.pack(side="left", padx=(0, 6))
        ref_tip = "チェックした参照先のタブ名・IDを今回だけ共有します（「シート名や文字も共有する」選択時のみ有効）．"
        ui.tooltip(ref_label, ref_tip)
        for book in books:
            var = tk.BooleanVar(self.root, value=book in self.books.books)
            self.reference_vars[book] = var
            check = ttk.Checkbutton(
                self.reference_box,
                variable=var,
                text=f"{self.pseudonyms.spreadsheet(book)}",
                command=lambda book=book: self._toggle_reference(book),
                state="normal" if self.choice.get() == "full" else "disabled",
            )
            check.pack(side="left", padx=(0, 8))
            ui.tooltip(check, ref_tip)

    def failed(self, _type, exc, _traceback):
        access.record_error(exc)
        self.bundle = None
        self.share_button.configure(state="disabled")
        self.files.delete(0, "end")
        self.show()
        self.summary.configure(
            text="GASソースを処理できませんでした．ファイルを確認して「再読み込み」を押してください．"
        )

    def reload(self):
        previous_name = None
        selected = self.files.curselection()
        if selected and selected[0] < len(self.entries):
            previous_name = self.entries[selected[0]].name
        self.bundle = prepare(
            self.project,
            self.spreadsheet_id,
            self.choice.get(),
            self.pseudonyms,
            self.full_books,
            standalone=self.standalone,
        )
        self._last_signature = self._folder_signature()
        bundle = self.bundle
        self._show_references(bundle)
        what = (
            f"対象　{bundle.title or 'スプレッドシート'}（{self.spreadsheet_id}）"
            if self.spreadsheet_id
            else f"対象　{self.standalone}"
        )
        self.target.configure(text=f"案件　{self.project.name}　｜　{what}")
        folder = bundle.folder / "gas"
        try:  # Shown to the person only; 「パスをコピー」 still gives the full path.
            folder = Path("~") / folder.absolute().relative_to(Path.home())
        except ValueError:
            pass
        self.folder.configure(text=f"配置フォルダ　{folder}")
        self.files.delete(0, "end")
        self.entries = [*bundle.results, *(gas_redact.Result(name, None, reason) for name, reason in bundle.skipped)]
        current_names = {r.name for r in bundle.shared}
        self.included = current_names - self.excluded
        restore_idx = 0
        counts = Counter()
        for idx, result in enumerate(self.entries):
            counts.update(result.counts)
            count = sum(result.counts.values())
            suffix = f"  [伏せ字 {count}]" if count else ""
            mark = (
                ("共有" if result.name in self.included else "除外")
                if result.text is not None
                else ("対象外" if idx >= len(bundle.results) else "非開示")
            )
            if result.name == previous_name and idx < len(bundle.results):
                restore_idx = idx
            self.files.insert("end", f"{mark}　{result.name}{suffix}")
        hidden, secrets_found = sum(counts.values()), counts["secret"]
        withheld = len(self.entries) - len(bundle.shared)
        self.summary.configure(
            text=(
                f"共有 {len(self.included)} 件／非共有 {withheld + len(current_names - self.included)} 件・伏せ字 {hidden}（認証情報 {secrets_found}）・関数名等は原本のまま"
                if bundle.results or bundle.skipped
                else "ファイルがありません．「配置先・取込操作」から追加してください．"
            )
        )
        if not self._folder_user_toggled:
            self._set_folder_panel_visible(not (bundle.results or bundle.skipped))
        self.share_button.configure(state="normal" if self.included else "disabled")
        self.toggle_file.configure(state="normal" if bundle.shared else "disabled")
        if self.entries:
            self.files.selection_set(restore_idx)
            self.files.see(restore_idx)
        self.show()

    def show(self):
        self.preview.configure(state="normal")
        self.preview.delete("1.0", "end")
        self._disclosed = False
        selected = self.files.curselection()
        if selected:
            result = self.entries[selected[0]]
            mark = ("共有" if result.name in self.included else "除外") if result.text is not None else "非開示"
            self.selected_file_label.configure(text=f"{result.name}（{mark}）")
            self.toggle_file.configure(
                text="このファイルを共有しない" if result.name in self.included else "このファイルを共有する",
                state="normal" if result.text is not None else "disabled",
            )
            text, self._disclosed = preview_body(result, self.included)
            self.preview.insert("1.0", text)
            if self._disclosed:
                # Only the shared body reaches here; withheld and excluded files are never lexed or coloured.
                spans = syntax_spans(result.name, text)
                spans += (
                    (tag, m.start(), m.end()) for tag, pattern in _PREVIEW_PATTERNS for m in pattern.finditer(text)
                )
                starts = [0, *(m.end() for m in re.finditer("\n", text))]

                def index(offset):  # line.column: "1.0+Nc" makes Tk walk from the top for every tag on a large file
                    line = bisect.bisect_right(starts, offset)
                    return f"{line}.{offset - starts[line - 1]}"

                ranges = {}
                for tag, start, end in spans:
                    if end > start:
                        ranges.setdefault(tag, []).extend((index(start), index(end)))
                for tag, indices in ranges.items():
                    self.preview.tag_add(tag, *indices)
        else:
            self.selected_file_label.configure(text="ファイル未選択")
        self.preview.configure(state="disabled")
        lines = int(self.preview.index("end-1c").split(".")[0]) if self._disclosed else 0
        self.gutter.configure(width=self._gutter_font.measure("0" * max(3, len(str(lines)))) + 12)
        self._draw_line_numbers()
        self._find_at = -1
        self._find_state.reset()
        self.find()

    def _draw_line_numbers(self):
        from spsheet_core import review_style as ui

        self.gutter.delete("all")
        if not self._disclosed:
            return
        line = int(self.preview.index("@0,0").split(".")[0])
        last = int(self.preview.index("end-1c").split(".")[0])
        right = int(self.gutter.cget("width")) - 6
        while line <= last:
            info = self.preview.dlineinfo(f"{line}.0")
            if info is None:
                break
            self.gutter.create_text(right, info[1], text=str(line), anchor="ne", font=self._gutter_font, fill=ui.MUTED)
            line += 1

    def find(self, advance=False):
        """Highlight up to _FIND_LIMIT literal matches; Enter steps through every match."""
        import tkinter as tk

        needle = self.find_text.get()
        if not needle or not self._disclosed:
            self.preview.tag_remove("found", "1.0", "end")
            self.preview.tag_remove("found_current", "1.0", "end")
            self._find_state.reset()
            self._find_at = -1
            self.find_status.configure(text="")
            return
        length = tk.IntVar(self.root)

        def find_from(target, start):
            origin = "1.0" if start is None else start
            if self.preview.compare(origin, ">=", "end"):
                return None
            index = self.preview.search(target, origin, stopindex="end", exact=True, nocase=True, count=length)
            if not index or not length.get():
                return None
            return (index, f"{index}+{length.get()}c")

        if not advance or self._find_state.query != needle:
            self.preview.tag_remove("found", "1.0", "end")
            self.preview.tag_remove("found_current", "1.0", "end")
            hits = self._find_state.scan(needle, find_from)
            if hits:
                indices = []
                for start, end in hits:
                    indices.extend((start, end))
                self.preview.tag_add("found", *indices)
            self._find_at = -1
        if advance:
            self.preview.tag_remove("found_current", "1.0", "end")
            span = self._find_state.advance(needle, find_from)
            if span is not None:
                self.preview.tag_add("found_current", span[0], span[1])
                self.preview.see(span[0])
                self._find_at = self._find_state.position - 1
            else:
                self._find_at = -1
        self.find_status.configure(text=self._find_state.status_text())

    def toggle_included(self):
        selected = self.files.curselection()
        if not selected:
            return
        result = self.entries[selected[0]]
        if result.text is None:
            return
        if result.name in self.included:
            self.excluded.add(result.name)
        else:
            self.excluded.discard(result.name)
        self.reload()

    def copy_folder_path(self):
        if not self.bundle:
            return
        from spsheet_core import review_style as ui

        if ui.copy_text(self.root, str(self.bundle.folder / "gas")):
            self.summary.configure(text="配置フォルダのパスをコピーしました．")

    def open(self):
        if not self.bundle:
            return
        try:
            open_folder(self.bundle.folder / "gas")
        except OSError:
            self.summary.configure(text="配置先を開けません．「パスをコピー」で場所を確認してください．")

    def add_files(self):
        from tkinter import filedialog

        paths = filedialog.askopenfilenames(
            parent=self.root,
            title="GASソースを選択",
            filetypes=[("GASソース", "*.gs *.js *.html *.htm appsscript.json"), ("すべてのファイル", "*")],
        )
        if not paths:
            return
        self._copy_sources(paths)

    def add_folder(self):
        from tkinter import filedialog, messagebox

        folder = filedialog.askdirectory(parent=self.root, title="GASソースのフォルダを選択")
        if not folder:
            return
        root = Path(folder)
        paths = [
            p
            for p in self._iter_safe_files(root)
            if (p.suffix.lower() in SOURCE_SUFFIXES or p.name == MANIFEST)
            and len(p.relative_to(root).parts) <= MAX_DEPTH
        ]
        if not paths:
            messagebox.showinfo("対象ファイルなし", ".gs，.js，.html，.htm のファイルがありません．", parent=self.root)
            return
        if len(paths) > MAX_FILES:
            messagebox.showerror(
                "追加できません", f"一度に追加できるのは{MAX_FILES}ファイルまでです．", parent=self.root
            )
            return
        self._copy_sources(paths, root)

    def _copy_sources(self, paths, source_root=None):
        from tkinter import messagebox

        copied = []
        try:
            destination = _drop_gas_folder(self.project, self.bundle.folder)
            names = [
                Path(path).relative_to(source_root).as_posix() if source_root else Path(path).name for path in paths
            ]
            validate_relative_names(names)
            targets = [_drop_target(destination, name) for name in names]
            if any(target.exists() for target in targets):
                raise FileExistsError
            for path, target in zip(paths, targets):
                parent = destination
                for part in target.relative_to(destination).parts[:-1]:
                    parent = projects.direct(parent / part)
                    parent.mkdir(mode=0o700, exist_ok=True)
                with Path(path).open("rb") as source, private_open(target) as output:
                    copied.append(target)
                    shutil.copyfileobj(source, output)
        except OSError, ValueError:
            for target in copied:  # All or nothing: a half-imported set would be shared as if complete.
                target.unlink(missing_ok=True)
            messagebox.showerror(
                "追加できません",
                "同名ファイルがあるか，ファイルを読み込めません．既存ファイルは上書きしていません．",
                parent=self.root,
            )
            return
        self.reload()

    def paste_source(self):
        import tkinter as tk
        from tkinter import messagebox, ttk

        from spsheet_core import review_style as ui

        dialog = ui.modal_dialog(self.root, title="GASソースを貼り付け")
        ui.fit_window(dialog, 760, 520, min_width=480, min_height=340)
        outer = ttk.Frame(dialog, padding=12)
        outer.pack(fill="both", expand=True)
        name = tk.StringVar(dialog, "Code.gs")

        def save():
            filename = name.get().strip()
            if Path(filename).name != filename or Path(filename).suffix.lower() not in SOURCE_SUFFIXES:
                messagebox.showerror(
                    "ファイル名を確認", ".gs，.js，.html，.htm のファイル名を入力してください．", parent=dialog
                )
                return
            try:
                path = _drop_target(_drop_gas_folder(self.project, self.bundle.folder), filename)
            except OSError, ValueError:
                messagebox.showerror("追加できません", "配置先がリンクか，フォルダを確認できません．", parent=dialog)
                return
            if path.exists():
                messagebox.showerror(
                    "追加できません", "同名ファイルがあります．既存ファイルは上書きしていません．", parent=dialog
                )
                return
            try:
                with private_open(path) as output:
                    output.write(editor.get("1.0", "end-1c").encode("utf-8"))
            except OSError, ValueError:
                messagebox.showerror("追加できません", "ソースを保存できませんでした．", parent=dialog)
                return
            dialog.destroy()
            self.reload()

        closing_dialog = [False]

        def discard_dialog():
            # Typed source or an edited filename is unsaved input: confirm once
            # before losing it, yielding Escape to any modal child over this dialog.
            from spsheet_core import task_shell

            if closing_dialog[0]:
                return
            closing_dialog[0] = True
            try:
                edited_name = name.get().strip()
                items = task_shell.unsaved_items(
                    input_text=editor.get("1.0", "end-1c"),
                    extras=("ファイル名の変更",) if edited_name and edited_name != "Code.gs" else (),
                )
                if not task_shell.confirm_discard(
                    dialog, items, title="入力を破棄", consequence="貼り付けた内容は保存されません．"
                ):
                    return
                dialog.destroy()
            finally:
                closing_dialog[0] = False

        ui.button_row(
            outer,
            (
                {"text": "キャンセル", "command": discard_dialog, "pack": {"side": "left"}},
                {
                    "key": "add",
                    "text": "追加する",
                    "style": "Primary.TButton",
                    "command": save,
                    "pack": {"side": "right"},
                },
            ),
            side="bottom",
            fill="x",
            pady=(8, 0),
        )
        ui.divider(outer, side="bottom", pady=(8, 0))
        ttk.Label(outer, text="ファイル名", style="Strong.TLabel").pack(anchor="w", pady=(0, 2))
        ttk.Entry(outer, textvariable=name).pack(fill="x", pady=(0, 8))
        editor_frame = ttk.Frame(outer)
        editor_frame.pack(fill="both", expand=True)
        editor = ui.text_box(editor_frame, mono=True, wrap="none", scroll="yx", width=80, height=18)
        editor.pack(side="left", fill="both", expand=True)
        dialog.protocol("WM_DELETE_WINDOW", discard_dialog)
        ui.activate_modal(dialog, on_escape=lambda _e: discard_dialog(), guard_modal_child=True, focus=editor)

    def _confirm_close(self, *, feedback_sent=False):
        if (
            getattr(self, "_committed", False)
            or getattr(self, "result", None) is not None
            or (self.shell is not None and getattr(self.shell, "committed", False))
        ):
            return True
        from spsheet_core import task_shell

        shared_names = {r.name for r in self.bundle.shared} if self.bundle is not None else ()
        feedback_texts = self.feedback.pending_texts() if self.feedback is not None else ()
        items = gas_share_unsaved_items(
            bundle_present=self.bundle is not None,
            choice=self.choice.get(),
            initial_choice=self._initial_choice,
            excluded=self.excluded,
            shared_names=shared_names,
            selected_books=self.books.books,
            initial_books=self._initial_books,
            feedback_texts=feedback_texts,
            feedback_sent=feedback_sent,
        )
        consequence = ""
        if feedback_sent:
            consequence = (
                "今回は共有せずに終了します．入力したAIへのメッセージは送信されます．"
                if feedback_texts
                else "今回は共有せずに終了します．"
            )
        return task_shell.confirm_discard(self.root, items, title="入力を破棄", consequence=consequence)

    def cancel(self):
        if getattr(self, "_cancelling", False):
            return
        self._cancelling = True
        try:
            if not self._confirm_close(feedback_sent=True):
                return
            if self.feedback is not None and not self.feedback.commit():
                return
            self.root.destroy()
        finally:
            self._cancelling = False

    def reject(self):
        from spsheet_core import review_frame

        if review_frame.confirm_reject(self.root, REJECT_EFFECT) and self.feedback.commit():
            self.result = REJECTED
            self._committed = True
            if self.shell is not None:
                self.shell.mark_committed()
            self.root.destroy()

    def _escape(self):
        # Escape belongs to a modal child (paste dialog, file dialog, message
        # box, combobox popdown) while one is open; closing this screen under
        # it would stack the discard confirmation over the child. The window
        # close button keeps the unguarded close() path, as in task_shell.
        if self.shell is not None:
            child_open = self.shell._modal_child_open()
        else:
            from spsheet_core.task_shell import modal_child_open

            child_open = modal_child_open(self.root)
        if not child_open:
            self.close()

    def close(self):
        if getattr(self, "_cancelling", False):
            return
        self._cancelling = True
        try:
            if not self._confirm_close(feedback_sent=False):
                return
            if self.feedback is not None:
                self.feedback.clear()
            self.root.destroy()
        finally:
            self._cancelling = False

    def share(self):
        from tkinter import messagebox

        bundle = self.bundle
        included = frozenset(self.included)
        if not bundle or not included:
            return
        level = "シート名や文字も共有する" if bundle.disclosure == "full" else "シート名や文字を伏せる"
        shown = {book for r in bundle.results if r.name in included and r.text is not None for book in r.revealed}
        others = len(shown - {self.spreadsheet_id})
        detail = f"選んだ参照先 {others} 件も含めます．" if others else ""
        if messagebox.askyesno(
            "AIに共有",
            f"{self.target.cget('text')}\n{len(included)} ファイルを{level}形でAIに共有します．{detail}"
            "新しい版を共有します．以前に共有した版も残ります．",
            parent=self.root,
            default="no",
        ):
            if bundle is not self.bundle or included != self.included:
                return  # A reload during the dialog invalidates this confirmation.
            if not self.feedback.commit():
                return
            omitted = len(bundle.shared) - len(included)
            bundle.results = [r for r in bundle.results if r.name in included or r.text is None]
            bundle.skipped.extend([("", "利用者が共有対象から外したファイル")] * omitted)
            self.result = bundle
            self._committed = True
            if self.shell is not None:
                self.shell.mark_committed()
            self.root.destroy()


def review(project, spreadsheet_id, pseudonyms, full_books=None, *, standalone=STANDALONE, reason=None):
    """Preview for this share only: the choice starts masked and is never stored."""
    from spsheet_core.task_shell import TaskReviewShell

    shell = TaskReviewShell()
    root = shell.root
    try:
        app = GasReview(
            root, project, spreadsheet_id, pseudonyms, full_books, standalone=standalone, shell=shell, reason=reason
        )
        root.wait_window(root)
        if app.result is REJECTED:
            return REJECTED
        if app.bundle is None:
            raise ReviewFailed()
        return app.result
    finally:
        shell.destroy()
