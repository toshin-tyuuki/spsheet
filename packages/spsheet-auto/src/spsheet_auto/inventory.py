"""人のGoogleログインで，スプレッドシートと独立型GASの棚卸しを記録する．

``spsheet-auto inventory`` の本体．検出する情報（ID，名前，親フォルダや
共有ドライブ，更新時刻）と，内容の開示（構造やGASのソース）は分離する．
内容を保存するのは，人がフォルダを指定した場合だけである．通常のセル値と
フォームの回答は取得しない．結果は実行ユーザーの非公開フォルダ
（既定は ~/.spsheet-auto/inventory/）に保存する．AIには，人が
inventory-share で確認した内容だけを渡す．
実行は人だけが行う．AIからの実行は，実行前フックとこのコマンド自身が止める．
"""

import hashlib
import os
import re
import secrets
import threading
import time
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from spsheet_core import access, json_bytes, projects, require_person
from spsheet_core.google import MAX_WAIT, TIMEOUT, retry_delay

DRIVE_BASE = "https://www.googleapis.com/drive/v3"
SCRIPT_BASE = "https://script.googleapis.com/v1"
SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet"
SCRIPT_MIME = "application/vnd.google-apps.script"
FORM_MIME = "application/vnd.google-apps.form"
FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
BASE_SCOPES = (
    # files.listで必要な情報はメタデータだけのため，内容への権限は求めない．
    "https://www.googleapis.com/auth/drive.metadata.readonly",
    "https://www.googleapis.com/auth/script.projects.readonly",
)
EXECUTION_SCOPES = (
    "https://www.googleapis.com/auth/script.metrics",
    "https://www.googleapis.com/auth/script.processes",
)
SCOPES = BASE_SCOPES + EXECUTION_SCOPES
# 関連の詳査で実際にフォーム／スプレッドシートの内容（リンク）を読む場合だけ足す．
FORM_READONLY_SCOPE = "https://www.googleapis.com/auth/forms.body.readonly"
SPREADSHEET_READONLY_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"


def required_scopes(executions=True, relation_scopes=()):
    scopes = list(SCOPES if executions else BASE_SCOPES)
    for scope in relation_scopes:
        if scope not in scopes:
            scopes.append(scope)
    return tuple(scopes)


FORMAT_VERSION = 1
RETRIABLE = {429, 500, 502, 503, 504}
# 関係の抽出規則と保存する本文の版．変えたら上げる．REUSABLE_VERSIONSにない版の結果からは引き継がない．
RELATION_VERSION = 6
REUSABLE_VERSIONS = {5, 6}  # 5との違いは見出しだけで，引き継ぐときに取り直す．
MAX_PAGES = 10000
# 同時に送る要求の数．Sheets APIの1人あたり毎分60回の枠を，少数の並列で使い切れる．
WORKERS = 4
# Sheetsの時間切れとみなす秒数．大きすぎる範囲は，再送せず分けて読み直す．
SLOW_SECONDS = 60
# 1件の対象で応答を得られない通信が続く時間の上限（回数制限の待ち時間は含めない）．超えたら失敗と記録して先へ進む．
# 応答が返れば数え直す．大きいだけのファイルを打ち切ると，再実行でも最初からになり終わらない．
TARGET_SECONDS = 15 * 60
# 完了がないときに，処理中の対象を知らせる間隔．
RUNNING_SECONDS = 30


class InventoryError(RuntimeError):
    """棚卸しを続けられない問題．HTTPステータスが分かれば保持する．"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status
        self.code = status  # spsheet_core.googleが，分割して取り直せる失敗かどうかの判定に使う．


def default_inventory_dir():
    return access.home() / "inventory"


def contents_dir():
    return default_inventory_dir() / "contents"


def save_content(text):
    """フォルダ走査で取得した本文を，内容のハッシュを名前にして非公開で保存する．"""
    path = contents_dir() / f"{hashlib.sha256(text.encode('utf-8')).hexdigest()}.json"
    if read_content(path.name) is None:
        save_private_text(path, text)
    return path


def read_content(name):
    """保存した本文のバイト列を返す．ないか，名前のハッシュと一致しなければNoneを返す．"""
    if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{64}\.json", name):
        return None
    try:
        raw = projects.direct(contents_dir() / name).read_bytes()
    except OSError, ValueError:
        return None
    return raw if hashlib.sha256(raw).hexdigest() == name[:64] else None


def _check_private(path):
    """保存先が非公開フォルダ配下か確認する．リンク先も解決して判定する．"""
    base = default_inventory_dir().resolve()
    target = Path(path).resolve()
    if target != base and base not in target.parents:
        raise ValueError("保存先は非公開フォルダにしてください．")
    return target


FOLDER_TARGETS = (
    "--folder は --form-id，--sheet-id，--gas-id と併用できません．配下のファイルはすべて調べます．"
    "ファイルに結び付いたGASは --script-id で指定してください．"
)


def _text(value):
    return value if isinstance(value, str) and value else None


def _texts(value):
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _in_order(function, items, workers, tick=None):
    """functionを並列に呼び，結果をitemsの順に返す．workersが1なら順番に呼ぶ．tickは待つ間に繰り返し呼ぶ．"""
    items = list(items)
    if workers <= 1 or len(items) <= 1:
        yield from map(function, items)
        return
    from concurrent.futures import Future, wait

    futures = [Future() for _ in items]
    pending = deque(zip(futures, items))

    def work():
        while True:
            try:
                future, item = pending.popleft()
            except IndexError:
                return
            try:
                future.set_result(function(item))
            except BaseException as exc:
                future.set_exception(exc)

    # ThreadPoolExecutorは終了時に通信中の要求を待つ．Ctrl+Cですぐ終われるようdaemonにする．
    for _ in range(min(workers, len(items))):
        threading.Thread(target=work, daemon=True).start()
    try:
        for future in futures:
            # Windowsでは時間制限のない待機をCtrl+Cで中断できない．
            while not future.done():
                wait([future], timeout=0.5)
                if tick:
                    tick()
            yield future.result()
    finally:
        pending.clear()


def normalize_drive_file(raw, mime_type):
    """Driveのファイル情報から，棚卸しに必要な項目だけを残す．"""
    if not isinstance(raw, dict) or raw.get("mimeType") != mime_type:
        return None
    file_id = _text(raw.get("id"))
    if file_id is None:
        return None
    return {
        "id": file_id,
        "name": raw.get("name") if isinstance(raw.get("name"), str) else "",
        "mimeType": mime_type,
        "parents": _texts(raw.get("parents")),
        "driveId": _text(raw.get("driveId")),
        "createdTime": _text(raw.get("createdTime")),
        "modifiedTime": _text(raw.get("modifiedTime")),
        "trashed": raw.get("trashed") is True,
    }


def _drive_pages(transport, query, *, drive_id=None, extra=""):
    """共有ドライブを含めて検索し，応答をページ順に返す．"""
    token = None
    seen_tokens = set()
    for _ in range(MAX_PAGES):
        params = {
            "q": query,
            "pageSize": "1000",
            "fields": (
                "nextPageToken,incompleteSearch,files(id,name,mimeType,parents,driveId,"
                f"createdTime,modifiedTime,trashed{extra})"
            ),
            "corpora": "drive" if drive_id else "allDrives",
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
        }
        if drive_id:
            params["driveId"] = drive_id
        if token:
            params["pageToken"] = token
        page = transport.get_json(f"{DRIVE_BASE}/files", params)
        if not isinstance(page, dict) or not isinstance(page.get("files", []), list):
            raise InventoryError("Driveの応答を確認できません．")
        token = page.get("nextPageToken")
        if token is not None and not isinstance(token, str):
            raise InventoryError("Driveのページトークンを確認できません．")
        yield page
        if not token:
            return
        if token in seen_tokens:
            raise InventoryError("Driveのページトークンを確認できません．")
        seen_tokens.add(token)
    raise InventoryError("Driveのページ数が多すぎます．")


def enumerate_drive_files(transport, mime_type, *, progress=None):
    """共有ドライブを含めて該当ファイルをページ順に列挙する．

    progressが指定された場合は，ページごとに (ページ番号，これまでの件数) を呼ぶ．
    """
    files, by_id, skipped, duplicates, incomplete = [], {}, 0, 0, False
    for page_no, page in enumerate(_drive_pages(transport, f"mimeType = '{mime_type}' and trashed = false"), 1):
        if page.get("incompleteSearch") is True:
            incomplete = True
        for raw in page.get("files", []):
            entry = normalize_drive_file(raw, mime_type)
            if entry is None:
                skipped += 1
            elif entry["id"] in by_id:
                duplicates += 1
            else:
                by_id[entry["id"]] = entry
                files.append(entry)
        if progress:
            progress(page_no, len(files))
    files.sort(key=lambda entry: (entry["name"].casefold(), entry["id"]))
    return files, {"skipped": skipped, "duplicates": duplicates, "incomplete_search": incomplete}


def parse_folder(value):
    """フォルダのURLまたはIDからIDを取り出す．"""
    found = re.search(r"/folders/([A-Za-z0-9_-]+)", value)
    ident = found[1] if found else value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", ident):
        raise ValueError("フォルダのURLまたはIDを確認できません．")
    return ident


def enumerate_folder(transport, folder_id, *, progress=None):
    """フォルダとその配下を階層ごとに列挙し，(階層の記録，種類別のファイル，列挙の状態) を返す．

    ショートカットの先は，フォルダの外にあり得るため調べない．
    """
    raw = transport.get_json(
        f"{DRIVE_BASE}/files/{quote(folder_id, safe='')}",
        {"fields": "id,name,mimeType,driveId", "supportsAllDrives": "true"},
    )
    root = normalize_drive_file(raw, FOLDER_MIME)
    if root is None:
        raise InventoryError("フォルダを確認できません．")

    folders = {root["id"]: {"id": root["id"], "name": root["name"], "parentId": None, "path": root["name"]}}
    files = {SPREADSHEET_MIME: [], SCRIPT_MIME: [], FORM_MIME: []}
    shortcuts, others, seen = [], {}, {root["id"]}
    skipped = duplicates = page_no = 0
    incomplete = False
    level = [root["id"]]
    while level:
        found = []
        for start in range(0, len(level), 50):  # 検索条件が長くなりすぎないよう，フォルダ50件ずつ調べる．
            parents = " or ".join(f"'{ident}' in parents" for ident in level[start : start + 50])
            pages = _drive_pages(
                transport,
                f"({parents}) and trashed = false",
                drive_id=root["driveId"],
                extra=",shortcutDetails(targetId,targetMimeType)",
            )
            for page in pages:
                page_no += 1
                incomplete = incomplete or page.get("incompleteSearch") is True
                for raw in page.get("files", []):
                    mime = raw.get("mimeType") if isinstance(raw, dict) else None
                    entry = normalize_drive_file(raw, mime) if isinstance(mime, str) else None
                    if entry is None or not re.fullmatch(r"[A-Za-z0-9_-]+", entry["id"]):
                        skipped += 1
                        continue
                    if entry["id"] in seen:
                        duplicates += 1
                        continue
                    seen.add(entry["id"])
                    parent = next((ident for ident in entry["parents"] if ident in folders), None)
                    entry["path"] = folders[parent]["path"] if parent else None
                    if mime == FOLDER_MIME:
                        folders[entry["id"]] = {
                            "id": entry["id"],
                            "name": entry["name"],
                            "parentId": parent,
                            "path": f"{entry['path'] or '?'}/{entry['name']}",
                        }
                        found.append(entry["id"])
                    elif mime in files:
                        files[mime].append(entry)
                    elif mime == SHORTCUT_MIME:
                        details = raw.get("shortcutDetails")
                        details = details if isinstance(details, dict) else {}
                        shortcuts.append(
                            {
                                "id": entry["id"],
                                "name": entry["name"],
                                "path": entry["path"],
                                "targetId": _text(details.get("targetId")),
                                "targetMimeType": _text(details.get("targetMimeType")),
                            }
                        )
                    else:
                        others[mime] = others.get(mime, 0) + 1
                if progress:
                    progress(page_no, len(seen) - 1)
        level = found
    for entries in [*files.values(), shortcuts]:
        entries.sort(key=lambda entry: ((entry["path"] or "").casefold(), entry["name"].casefold(), entry["id"]))
    record = {
        "id": root["id"],
        "name": root["name"],
        "folders": sorted(folders.values(), key=lambda entry: (entry["path"].casefold(), entry["id"])),
        "shortcuts": shortcuts,
        "otherFiles": dict(sorted(others.items())),
    }
    stats = {"skipped": skipped, "duplicates": duplicates, "incomplete_search": incomplete, "ids": seen}
    return record, files, stats


def _metric_total(entries):
    total, latest = 0, None
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        try:
            total += int(entry.get("value"))
        except TypeError, ValueError:
            continue
        end = _text(entry.get("endTime"))
        if end and (latest is None or end > latest):
            latest = end
    return total, latest


def summarize_metrics(raw):
    """直近7日（DAILY）の実行数，失敗数と有効ユーザー数の合計にまとめる．"""
    if not isinstance(raw, dict):
        raise InventoryError("実行指標の応答を確認できません．")
    executions, exec_end = _metric_total(raw.get("totalExecutions"))
    failures, fail_end = _metric_total(raw.get("failedExecutions"))
    active, _ = _metric_total(raw.get("activeUsers"))
    latest = max((value for value in (exec_end, fail_end) if value), default=None)
    return {
        "granularity": "DAILY",
        "totalExecutions": executions,
        "failedExecutions": failures,
        # 日ごとの合計なので，人数ではなく「ユーザー日数」の合計として読む．
        "activeUserDays": active,
        "latestEndTime": latest,
    }


def summarize_processes(raw):
    """先頭ページの実行記録を実行状態と種類の件数にまとめる．"""
    if not isinstance(raw, dict) or not isinstance(raw.get("processes", []), list):
        raise InventoryError("実行記録の応答を確認できません．")
    processes = raw.get("processes", [])
    statuses, types, latest = {}, {}, None
    for process in processes:
        if not isinstance(process, dict):
            continue
        status = _text(process.get("processStatus")) or "PROCESS_STATUS_UNSPECIFIED"
        kind = _text(process.get("processType")) or "PROCESS_TYPE_UNSPECIFIED"
        statuses[status] = statuses.get(status, 0) + 1
        types[kind] = types.get(kind, 0) + 1
        start = _text(process.get("startTime"))
        if start and (latest is None or start > latest):
            latest = start
    return {
        "sampled": len(processes),
        "hasNextPage": bool(_text(raw.get("nextPageToken"))),
        "statuses": dict(sorted(statuses.items())),
        "types": dict(sorted(types.items())),
        "latestStartTime": latest,
    }


def _failure(endpoint, status):
    return {"endpoint": endpoint, "httpStatus": status}


def _execution_error(value):
    return isinstance(value, dict) and "error" in value


def fetch_script_project(transport, script_id, *, executions=True):
    """scriptIdから親ID等を取得し，可能な範囲で実行状況も照合する．

    親IDは，設定された親（スプレッドシート等）のDrive IDである．
    親IDがなければ独立型スクリプトとして扱う．ソースは取得しない．
    """
    try:
        raw = transport.get_json(f"{SCRIPT_BASE}/projects/{quote(script_id, safe='')}", {})
    except InventoryError as exc:
        return {
            "scriptId": script_id,
            "title": None,
            "parentId": None,
            "createTime": None,
            "updateTime": None,
            "status": "failed",
            "error": _failure("projects.get", exc.status),
            "executions": {"metrics": None, "processes": None},
        }
    if not isinstance(raw, dict) or raw.get("scriptId") != script_id:
        return {
            "scriptId": script_id,
            "title": None,
            "parentId": None,
            "createTime": None,
            "updateTime": None,
            "status": "failed",
            "error": _failure("projects.get", None),
            "executions": {"metrics": None, "processes": None},
        }
    record = {
        "scriptId": script_id,
        "title": raw.get("title") if isinstance(raw.get("title"), str) else "",
        "parentId": _text(raw.get("parentId")),
        "createTime": _text(raw.get("createTime")),
        "updateTime": _text(raw.get("updateTime")),
        "status": "ok",
        "executions": {"metrics": None, "processes": None},
    }
    return add_executions(transport, record) if executions else record


def add_executions(transport, record):
    """照合できたスクリプトの記録に，取得できる範囲の実行状況を加えて返す．"""
    script_id = record["scriptId"]
    try:
        raw_metrics = transport.get_json(
            f"{SCRIPT_BASE}/projects/{quote(script_id, safe='')}/metrics", {"metricsGranularity": "DAILY"}
        )
        record["executions"]["metrics"] = summarize_metrics(raw_metrics)
    except InventoryError as exc:
        record["executions"]["metrics"] = {"error": _failure("projects.getMetrics", exc.status)}
    try:
        raw_processes = transport.get_json(
            f"{SCRIPT_BASE}/processes:listScriptProcesses", {"scriptId": script_id, "pageSize": "50"}
        )
        record["executions"]["processes"] = summarize_processes(raw_processes)
    except InventoryError as exc:
        record["executions"]["processes"] = {"error": _failure("processes.listScriptProcesses", exc.status)}
    return record


class _RecordingTransport:
    """詳細GETが値を返したことだけを覚える．本文は覚えない．"""

    def __init__(self, transport):
        self._transport = transport
        self.received = False

    def get_json(self, url, params):
        result = self._transport.get_json(url, params)
        self.received = True
        return result


def _fetch_links(transport, kind, ident, *, parent_id=None, parent_kind=None, **options):
    """関連詳査を別担当の inventory_fetch へ委ねる（遅延importで循環を避ける）．"""
    import importlib

    module = importlib.import_module("spsheet_auto.inventory_fetch")
    return module.fetch_links(transport, kind, ident, parent_id=parent_id, parent_kind=parent_kind, **options)


def _structure_links(path):
    """構造JSONからの関連抽出を別担当の inventory_links へ委ねる．"""
    import importlib

    module = importlib.import_module("spsheet_auto.inventory_links")
    return module.structure_links(path)


def _collect_candidates(transport, pages):
    """スクリプト候補の取得を別担当の inventory_candidates へ委ねる（遅延import）．"""
    import importlib

    module = importlib.import_module("spsheet_auto.inventory_candidates")
    return module.collect_candidates(transport, pages)


def _valid_candidate_pages(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ValueError("候補ページ数を1〜100で指定してください．")
    return value


def parse_target_ids(values=()):
    """--form-id／--sheet-id／--gas-idの値を重複なく集める．"""
    ids, seen = [], set()
    for value in values or ():
        ident = str(value).strip()
        if not ident or any(char.isspace() for char in ident) or "/" in ident or "\\" in ident:
            raise ValueError("対象IDの形式を確認できません．")
        if ident not in seen:
            seen.add(ident)
            ids.append(ident)
    return ids


def _valid_max_targets(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("関係を調べる件数の上限を確認できません．")
    return value


def _relation_scopes_needed(form_ids, sheet_ids, *, all_forms=False, all_sheets=False):
    scopes = []
    if form_ids or all_forms:
        scopes.append(FORM_READONLY_SCOPE)
    if sheet_ids or all_sheets:
        scopes.append(SPREADSHEET_READONLY_SCOPE)
    return tuple(scopes)


_CELL_LOCATION_RE = re.compile(r"[A-Z]{1,3}[1-9][0-9]*")
_SETTING_LOCATION_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


def _normalize_location(value):
    """位置情報は許可キーと型が一致する項目だけを残す．"""
    if not isinstance(value, dict):
        return None
    location = {}
    sheet_id = value.get("sheetId")
    if type(sheet_id) is int and sheet_id >= 0:
        location["sheetId"] = sheet_id
    cell = value.get("cell")
    if isinstance(cell, str) and _CELL_LOCATION_RE.fullmatch(cell):
        location["cell"] = cell
    setting = value.get("setting")
    if isinstance(setting, str) and _SETTING_LOCATION_RE.fullmatch(setting):
        location["setting"] = setting
    setting_index = value.get("settingIndex")
    if type(setting_index) is int and setting_index >= 0:
        location["settingIndex"] = setting_index
    target_sheet_id = value.get("targetSheetId")
    if type(target_sheet_id) is int and target_sheet_id >= 0:
        location["targetSheetId"] = target_sheet_id
    return location or None


def _normalize_edge(raw, known_ids):
    """辺を保存する．IDが確定しない辺はNoneのまま保持する．

    本文・数式等の余分なキーは保存しない．非機密な位置情報
    （line／dynamic／location）は，キーと型の許可リストに一致する
    場合だけ残す．位置が異なる辺を1件に潰さないためである．
    """
    if not isinstance(raw, dict):
        return None
    kinds = {}
    for key in ("fromKind", "toKind", "relation"):
        value = raw.get(key)
        if not isinstance(value, str) or not value:
            return None
        kinds[key] = value
    ids = {}
    for key in ("fromId", "toId"):
        value = raw.get(key)
        if value is None:
            ids[key] = None
        elif isinstance(value, str):
            ids[key] = value or None
        else:
            return None
    edge = {
        "fromKind": kinds["fromKind"],
        "fromId": ids["fromId"],
        "relation": kinds["relation"],
        "toKind": kinds["toKind"],
        "toId": ids["toId"],
    }
    resolved = raw.get("resolved")
    if edge["toId"] is None:
        resolved = False
    elif not isinstance(resolved, bool):
        resolved = edge["toId"] in (known_ids or {}).get(edge["toKind"], set())
    edge["resolved"] = resolved
    line = raw.get("line")
    if type(line) is int and line >= 1:
        edge["line"] = line
    dynamic = raw.get("dynamic")
    if isinstance(dynamic, bool):
        edge["dynamic"] = dynamic
    location = _normalize_location(raw.get("location"))
    if location is not None:
        edge["location"] = location
    return edge


def _edge_key(edge):
    """重複判定と並べ替えを兼ねるキー．NoneのIDでも比較でき，位置も区別する．"""
    location = edge.get("location") or {}
    return (
        edge["fromKind"],
        edge["fromId"] is not None,
        edge["fromId"] or "",
        edge["relation"],
        edge["toKind"],
        edge["toId"] is not None,
        edge["toId"] or "",
        edge["resolved"],
        "dynamic" in edge,
        edge.get("dynamic") is True,
        "line" in edge,
        edge.get("line") or 0,
        "sheetId" in location,
        location.get("sheetId") or 0,
        "cell" in location,
        location.get("cell") or "",
        "setting" in location,
        location.get("setting") or "",
        "settingIndex" in location,
        location.get("settingIndex") or 0,
        "targetSheetId" in location,
        location.get("targetSheetId") or 0,
    )


def _target_state(data):
    """対象の更新時刻と，解析結果を左右する親を返す関数を作る．変化を判定できない対象はNoneになる．

    フォームは，回答先の変更が更新時刻に表れる保証がないため，常にNoneとする．
    """
    sheets = {entry["id"]: entry for entry in data["spreadsheets"]}
    files = {entry["id"]: entry for entry in data["scriptFiles"]}
    projects = {project["scriptId"]: project for project in data["scriptProjects"]}

    def state(kind, ident):
        if kind == "spreadsheet":
            return sheets.get(ident, {}).get("modifiedTime")
        if kind != "script":
            return None
        project = projects.get(ident)
        if project is None:
            modified = files.get(ident, {}).get("modifiedTime")
            return modified and (modified, None, False, False)
        if project["status"] != "ok" or not project["updateTime"]:
            return None
        return (
            project["updateTime"],
            project["parentId"],
            bool(project.get("parentForm")),
            bool(project.get("parentSpreadsheet")),
        )

    return state


def _reusable_relations(previous, current):
    """前回の結果から，更新されていない対象の関係を {(種別，ID): 辺の一覧} で返す．"""
    if previous is None or previous["source"].get("relationVersion") not in REUSABLE_VERSIONS:
        return {}
    # 構造JSON由来の辺は，Googleから取得した辺と区別できない．
    if previous["summary"].get("structure_files"):
        return {}
    before, after = _target_state(previous), _target_state(current)
    found = {}
    for check in previous["relationChecks"]:
        key = (check["kind"], check["id"])
        content = check.get("content")
        if content and read_content(content) is None:
            continue
        if check["status"] == "ok" and before(*key) and before(*key) == after(*key):
            found[key] = []
    for edge in previous["relations"]:
        edges = found.get((edge["fromKind"], edge["fromId"]))
        if edges is not None and edge["relation"] != "boundTo":
            edges.append(edge)
    return found


def collect_inventory(
    transport,
    script_ids,
    *,
    executions=True,
    now=None,
    progress=None,
    relations=False,
    form_ids=(),
    sheet_ids=(),
    gas_ids=(),
    all_forms=False,
    all_sheets=False,
    all_gas=False,
    structure_jsons=(),
    max_targets=None,
    candidate_pages=None,
    previous=None,
    workers=1,
    folder=None,
):
    """Driveの列挙と，指定されたscriptIdの照合をまとめる．

    relationsが有効な場合だけ，Driveのフォーム列挙，既知scriptIdの親と
    フォーム／スプレッドシートの照合，対象指定時の関連詳査を行う．
    progressが指定された場合は，(種類，ページ番号，件数) を呼ぶ．
    種類は "spreadsheet"，"script"，"project"，"form"，"relation"．
    projectでは件数は照合対象の総数である．
    previousに前回の結果を渡すと，更新されていない対象の関係を引き継ぐ．
    folderにフォルダIDを渡すと，その配下だけを調べ，対象すべての本文も保存する．
    scriptIdは，自身か親が配下にあるものだけを残す．対象の個別指定とは併用できない．
    詳査の途中で中断された場合は，残りを未処理として記録し，そこまでの結果を返す．
    """
    form_ids = parse_target_ids(form_ids)
    sheet_ids = parse_target_ids(sheet_ids)
    gas_ids = parse_target_ids(gas_ids)
    max_targets = _valid_max_targets(max_targets)
    candidate_pages = _valid_candidate_pages(candidate_pages)
    if candidate_pages is not None and not executions:
        raise ValueError("候補の取得は実行状況の照合と併用してください．")
    structure_jsons = [Path(path) for path in (structure_jsons or ())]
    if folder:
        if form_ids or sheet_ids or gas_ids:
            raise ValueError(FOLDER_TARGETS)
        all_forms = all_sheets = all_gas = True
    relations = bool(
        relations
        or form_ids
        or sheet_ids
        or gas_ids
        or all_forms
        or all_sheets
        or all_gas
        or structure_jsons
        or max_targets is not None
    )
    # --gas-idはscriptIdとしても照合する（projects.getの対象へ加える）．
    effective_script_ids = []
    for script_id in list(script_ids or ()) + gas_ids:
        if script_id not in effective_script_ids:
            effective_script_ids.append(script_id)
    script_ids = effective_script_ids

    def page_progress(kind):
        return (lambda page, count: progress(kind, page, count)) if progress else None

    unlisted = {"skipped": 0, "duplicates": 0, "incomplete_search": False}
    folder_record = None
    if folder:
        folder_record, by_mime, sheet_stats = enumerate_folder(transport, folder, progress=page_progress("folder"))
        spreadsheets, script_files, forms = by_mime[SPREADSHEET_MIME], by_mime[SCRIPT_MIME], by_mime[FORM_MIME]
        script_stats = form_stats = unlisted
    else:
        listings = [(SPREADSHEET_MIME, "spreadsheet"), (SCRIPT_MIME, "script")]
        if relations:
            listings.append((FORM_MIME, "form"))
        listed = list(
            _in_order(
                lambda item: enumerate_drive_files(transport, item[0], progress=page_progress(item[1])),
                listings,
                workers,
            )
        )
        (spreadsheets, sheet_stats), (script_files, script_stats) = listed[:2]
        forms, form_stats = listed[2] if relations else ([], unlisted)
    sheets_by_id = {entry["id"]: entry for entry in spreadsheets}
    files_by_id = {entry["id"]: entry for entry in script_files}
    forms_by_id = {entry["id"]: entry for entry in forms}
    edges, edge_keys = [], set()

    def add_edge(raw):
        edge = _normalize_edge(raw, known)
        if edge is None:
            return False
        key = _edge_key(edge)
        if key in edge_keys:
            return False
        edge_keys.add(key)
        edges.append(edge)
        return True

    known = {
        "form": set(forms_by_id),
        "spreadsheet": set(sheets_by_id),
        "script": set(files_by_id) | set(script_ids),
    }
    projects = []
    outside_scripts = 0

    def fetch_project(script_id):
        """照合結果を返す．フォルダの外に結び付いたGASならNoneを返す．"""
        if folder:
            project = fetch_script_project(transport, script_id, executions=False)
            inside = script_id in sheet_stats["ids"] or project["parentId"] in sheet_stats["ids"]
            if project["status"] == "ok" and not inside:
                return None
            return add_executions(transport, project) if executions and project["status"] == "ok" else project
        return fetch_script_project(transport, script_id, executions=executions)

    for index, project in enumerate(_in_order(fetch_project, script_ids, workers), 1):
        if progress:
            progress("project", index, len(script_ids))
        if project is None:
            outside_scripts += 1
            continue
        script_id = project["scriptId"]
        parent_id = project["parentId"]
        project["parentKind"] = "bound" if parent_id else "standalone" if project["status"] == "ok" else "unknown"
        project["parentSpreadsheet"] = sheets_by_id.get(parent_id) if parent_id else None
        if relations:
            parent_form = forms_by_id.get(parent_id) if parent_id else None
            project["parentForm"] = parent_form
            if parent_id and project["status"] == "ok":
                if parent_form is not None:
                    to_kind, resolved = "form", True
                elif project["parentSpreadsheet"] is not None:
                    to_kind, resolved = "spreadsheet", True
                else:
                    to_kind, resolved = "unknown", False
                add_edge(
                    {
                        "fromKind": "script",
                        "fromId": script_id,
                        "relation": "boundTo",
                        "toKind": to_kind,
                        "toId": parent_id,
                        "resolved": resolved,
                    }
                )
        project["driveFile"] = files_by_id.get(script_id)
        projects.append(project)
    requested_scripts = len(script_ids)
    # 親を確認できないGASは，フォルダの外かもしれないため，ソースの取得対象にしない．
    script_ids = [project["scriptId"] for project in projects if not folder or project["status"] == "ok"]
    script_candidates = None
    if candidate_pages is not None:
        try:
            raw_candidates = _collect_candidates(transport, candidate_pages)
            if not isinstance(raw_candidates, dict):
                raise ValueError("候補の応答を確認できません．")
            script_candidates = raw_candidates
        except (InventoryError, ValueError, OSError) as exc:
            script_candidates = {"status": "failed", "error": {"httpStatus": getattr(exc, "status", None)}}
    supplied = set(effective_script_ids)
    fetched = [project for project in projects if project["status"] == "ok"]
    incomplete_search = bool(
        sheet_stats["incomplete_search"] or script_stats["incomplete_search"] or form_stats["incomplete_search"]
    )
    generated = now or datetime.now(timezone.utc)
    result = {
        "format_version": FORMAT_VERSION,
        "generated_at": generated.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": {
            "driveCorpora": "allDrives",
            "incompleteSearch": incomplete_search,
            "contentFetched": False,
            "contentParsed": False,
            "executions": bool(executions),
            "note": "ID，名前，親，共有ドライブと更新時刻だけを記録します．セル値とソースは取得しません．",
        },
        "spreadsheets": spreadsheets,
        "scriptFiles": script_files,
        "scriptProjects": projects,
        "summary": {
            "spreadsheets": len(spreadsheets),
            "script_files": len(script_files),
            "script_ids_requested": requested_scripts,
            "script_projects_fetched": len(fetched),
            "script_projects_failed": len(projects) - len(fetched),
            "bound_script_projects": sum(1 for project in fetched if project["parentKind"] == "bound"),
            "standalone_script_projects": sum(1 for project in fetched if project["parentKind"] == "standalone"),
            "bound_to_enumerated_spreadsheet": sum(
                1 for project in fetched if project["parentSpreadsheet"] is not None
            ),
            "bound_to_other_parent": sum(
                1 for project in fetched if project["parentId"] and project["parentSpreadsheet"] is None
            ),
            "execution_metric_failures": sum(
                1 for project in projects if _execution_error(project["executions"]["metrics"])
            ),
            "execution_process_failures": sum(
                1 for project in projects if _execution_error(project["executions"]["processes"])
            ),
            # 指定されなかったDrive上のスクリプトファイル．ダッシュボードで
            # scriptIdを確認して再実行すると，親IDと実行状況も照合できます．
            "script_files_without_project": sum(1 for entry in script_files if entry["id"] not in supplied),
            "skipped_drive_entries": sheet_stats["skipped"] + script_stats["skipped"] + form_stats["skipped"],
            "duplicate_drive_entries": sheet_stats["duplicates"]
            + script_stats["duplicates"]
            + form_stats["duplicates"],
            "incomplete_search": incomplete_search,
        },
    }
    if folder:
        result["folder"] = folder_record
        result["source"]["folderId"] = folder
        result["summary"].update(
            folders=len(folder_record["folders"]),
            shortcuts=len(folder_record["shortcuts"]),
            script_ids_outside_folder=outside_scripts,
        )
    if candidate_pages is not None:
        result["scriptCandidates"] = script_candidates
        candidates_status = script_candidates.get("status") if isinstance(script_candidates, dict) else None
        result["summary"].update(
            {
                "candidate_pages": candidate_pages,
                "script_candidates_status": candidates_status,
                "script_candidates_failed": 1 if candidates_status in ("failed", "partial") else 0,
            }
        )
    if not relations:
        return result

    # 詳査対象は実行前に固定する．検出された辺の先を勝手に追加取得しない．
    targets, target_keys = [], set()

    def add_target(kind, ident):
        if (kind, ident) not in target_keys:
            target_keys.add((kind, ident))
            targets.append({"kind": kind, "id": ident})

    for ident in form_ids:
        add_target("form", ident)
    for ident in sheet_ids:
        add_target("spreadsheet", ident)
    for ident in gas_ids:
        add_target("script", ident)
    if all_forms:
        for entry in forms:
            add_target("form", entry["id"])
    if all_sheets:
        for entry in spreadsheets:
            add_target("spreadsheet", entry["id"])
    if all_gas:
        for ident in script_ids:
            add_target("script", ident)
        for entry in script_files:
            add_target("script", entry["id"])
    # GASのソース取得は，明示した--gas-id／--all-gasだけが許可する．
    # --relationsや--structure-jsonと--script-idだけでは，対象に含めない．

    projects_by_id = {project["scriptId"]: project for project in projects}
    relation_checks = []
    relation_fetched = relation_failed = 0
    relation_received = relation_parse_failed = 0
    source_allowed = bool(gas_ids or all_gas)
    reusable = _reusable_relations(previous, result)
    contents = {
        (check["kind"], check["id"]): {"content": check["content"]}
        for check in (previous["relationChecks"] if reusable else ())
        if check.get("content")
    }
    # 見出しの決め方が古い本文は，構造と関係を引き継ぎ，見出しだけを取り直す．
    outdated = {
        key
        for key in reusable.keys() & contents.keys()
        if key[0] == "spreadsheet"
        and b'"sheets_without_headers"' not in (read_content(contents[key]["content"]) or b"")
    }
    headings_failed = 0
    reused = [
        target for target in targets if (key := (target["kind"], target["id"])) in reusable and key not in outdated
    ]
    for target in reused:
        key = target["kind"], target["id"]
        added = sum(1 for raw in reusable[key] if add_edge(raw))
        check = {"status": "ok", "relationCount": added, "received": False, "parsed": True, "reused": True}
        relation_checks.append({**target, **check, **contents.get(key, {})})
    remaining = [target for target in targets if target not in reused]
    to_fetch = remaining if max_targets is None else remaining[:max_targets]

    def not_processed(target, reason, *, received=False):
        relation_checks.append(
            {**target, "status": "not_processed", "reason": reason, "received": received, "parsed": False}
        )

    def fetch_target(target):
        """(辺の一覧またはNone, 応答を受信したか, HTTPステータス, 保存した本文の名前) を返す．"""
        kind, ident = target["kind"], target["id"]
        parent_id = parent_kind = None
        if kind == "script":
            project = projects_by_id.get(ident)
            if project is not None and project["status"] == "ok":
                parent_id = project["parentId"]
                if parent_id in forms_by_id:
                    parent_kind = "form"
                elif parent_id in sheets_by_id:
                    parent_kind = "spreadsheet"
                elif parent_id:
                    parent_kind = "unknown"
        recording = _RecordingTransport(transport)
        recording_by_target[kind, ident] = recording
        if begin := getattr(transport, "begin_target", None):
            begin()
        active[kind, ident] = time.monotonic()
        fetch_returned = False
        saved = []

        def save(text):
            recording.received = True
            path = save_content(text)
            saved.append(path.name)
            return path

        options = {"save": save} if folder else {}
        try:
            if (kind, ident) in outdated:
                options["refresh"] = read_content(contents[kind, ident]["content"])
            raw_edges = _fetch_links(recording, kind, ident, parent_id=parent_id, parent_kind=parent_kind, **options)
            fetch_returned = True
            if not isinstance(raw_edges, list):
                raise ValueError("関係の調査結果を確認できません．")
        except (InventoryError, ValueError, OSError) as exc:
            # 通信エラーと，受信後の解析失敗を区別する．例外の本文は記録しない．
            received = bool(getattr(exc, "response_received", False) or recording.received or fetch_returned)
            fetched_result = None, received, getattr(exc, "status", None), None
            if getattr(exc, "time_limit", False):
                over_limit.add((kind, ident))
        else:
            fetched_result = raw_edges, True, None, saved[0] if saved else None
        finished[kind, ident] = fetched_result
        active.pop((kind, ident), None)
        return fetched_result

    def record(target, fetched_result):
        nonlocal relation_received, relation_failed, relation_parse_failed, relation_fetched, headings_failed
        raw_edges, received, status, content = fetched_result
        relation_received += received
        key = target["kind"], target["id"]
        if key in outdated:
            # 見出しを取り直せなくても，前回の構造と関係は残す．次の--reuseでもう一度取り直す．
            headings_failed += content is None
            added = sum(1 for raw in reusable[key] if add_edge(raw))
            check = {"status": "ok", "relationCount": added, "received": received, "parsed": True, "reused": True}
            relation_checks.append({**target, **check, "content": content or contents[key]["content"]})
            return
        if raw_edges is None:
            relation_failed += 1
            relation_parse_failed += received
            check = {"status": "failed", "error": {"httpStatus": status}, "received": received, "parsed": False}
            if (target["kind"], target["id"]) in over_limit:
                check["reason"] = "time_limit"
        else:
            relation_fetched += 1
            added = sum(1 for raw in raw_edges if add_edge(raw))
            check = {"status": "ok", "relationCount": added, "received": True, "parsed": True}
            if content:
                check["content"] = content
        relation_checks.append({**target, **check})

    finished, recording_by_target, active, over_limit = {}, {}, {}, set()
    interrupted = False
    shown, shown_at = 0, time.monotonic()

    def show_progress():
        """完了した件数を示す．しばらく完了がなければ，処理中の対象と経過時間を示す．"""
        nonlocal shown, shown_at
        now = time.monotonic()
        if len(finished) > shown:
            shown, shown_at = len(finished), now
            progress("relation", shown, len(to_fetch))
        elif now - shown_at >= RUNNING_SECONDS and (running := list(active.items())):
            shown_at = now
            names = {**forms_by_id, **sheets_by_id, **files_by_id}
            titles = {ident: project.get("title") for ident, project in projects_by_id.items()}
            progress(
                "running",
                [
                    (titles.get(ident) or names.get(ident, {}).get("name") or ident, now - start)
                    for (_, ident), start in running
                ],
                None,
            )

    if any(target["kind"] == "script" for target in to_fetch) and not source_allowed:
        raise AssertionError("GASのソースは明示した対象だけを取得する．")  # 対象の組み立てと二重に守る．
    fetched_targets = _in_order(fetch_target, to_fetch, workers, tick=show_progress if progress else None)
    try:
        for target, fetched_result in zip(to_fetch, fetched_targets):
            record(target, fetched_result)
            if progress:
                show_progress()
    except KeyboardInterrupt:
        # 時間のかかる詳査だけは，中断までに取得した分を残す．
        interrupted = True
        fetched_targets.close()  # 新しい取得を始めない．通信中の要求は待たない．
    unprocessed = 0
    for target in to_fetch[len(relation_checks) - len(reused) :]:
        key = target["kind"], target["id"]
        # 並列の取得は，入力順では後の対象が先に終わることがある．
        if key in finished:
            record(target, finished[key])
        elif key in outdated:
            record(target, (None, False, None, None))
        else:
            unprocessed += 1
            recording = recording_by_target.get(key)
            received = bool(recording and recording.received)
            relation_received += received
            not_processed(
                target,
                "interrupted_in_flight" if recording else "interrupted",
                received=received,
            )
    for target in remaining[len(to_fetch) :]:
        if (target["kind"], target["id"]) in outdated:
            record(target, (None, False, None, None))
        else:
            unprocessed += 1
            not_processed(target, "max_targets")
    relation_not_processed = unprocessed
    # 単独GAS（Drive上のスクリプトファイルで未指定のもの）は候補として残す．
    relation_candidates = 0
    for entry in script_files:
        if entry["id"] in supplied or ("script", entry["id"]) in target_keys:
            continue
        relation_candidates += 1
        relation_checks.append(
            {"kind": "script", "id": entry["id"], "status": "candidate", "received": False, "parsed": False}
        )
    structure_failed = structure_ok = 0
    for path in structure_jsons:
        try:
            raw_edges = _structure_links(path)
            if not isinstance(raw_edges, list):
                raise ValueError("構造の応答を確認できません．")
        except (InventoryError, ValueError, OSError, RecursionError) as exc:
            structure_failed += 1
            relation_checks.append(
                {
                    "kind": "structure",
                    "id": str(path),
                    "status": "failed",
                    "error": {"httpStatus": getattr(exc, "status", None)},
                    "received": False,
                    "parsed": False,
                }
            )
        else:
            structure_ok += 1
            added = sum(1 for raw in raw_edges if add_edge(raw))
            relation_checks.append(
                {
                    "kind": "structure",
                    "id": str(path),
                    "status": "ok",
                    "relationCount": added,
                    "received": False,
                    "parsed": True,
                }
            )
    edges.sort(key=_edge_key)
    result["forms"] = forms
    result["relations"] = edges
    result["relationChecks"] = relation_checks
    result["source"]["relationsEnabled"] = True
    result["source"]["relationVersion"] = RELATION_VERSION
    # 受信と解析成功を別々に記録する．contentFetchedは実際に詳細応答を受信したこと，
    # contentParsedはそのうち少なくとも1対象の解析に成功したことを表す．
    # 構造JSONだけの場合はオフラインで読んだだけなので，Google側の受信とは区別する．
    detail_received = relation_received > 0
    detail_parsed = relation_fetched > 0
    result["source"]["contentFetched"] = detail_received
    result["source"]["contentParsed"] = detail_parsed
    if detail_received or structure_ok:
        sentences = ["ID，名前，親，共有ドライブと更新時刻を記録します．"]
        if detail_parsed:
            sentences.append("指定した対象の内容を読んで関係を調べましたが，セル値・数式・ソースの本文は保存しません．")
            if relation_parse_failed:
                sentences.append("受信後に解析できなかった対象があります．")
        elif detail_received:
            sentences.append(
                "指定した対象の内容を受信しましたが，解析できませんでした．セル値・数式・ソースの本文は保存しません．"
            )
        else:
            sentences.append("セル値とソースは取得しません．")
        if structure_ok:
            sentences.append("指定された構造JSONから参照を抽出しました．")
        result["source"]["note"] = "".join(sentences)
    if folder:
        result["source"]["note"] = (
            "指定したフォルダの階層と，配下の一覧・関係を記録します．スプレッドシートの構造と見出し，フォームの設問，"
            "GASのソースは，非公開フォルダの contents に保存します．通常のセル値とフォームの回答は取得しません．"
        )
    if reused or outdated:
        result["source"]["note"] += "更新されていない対象の関係は，前回の結果から引き継ぎました．"
    result["summary"].update(
        {
            "forms": len(forms),
            "relations": len(edges),
            "bound_to_enumerated_form": sum(1 for project in fetched if project.get("parentForm") is not None),
            "bound_to_enumerated_parent": sum(
                1 for edge in edges if edge["relation"] == "boundTo" and edge["resolved"]
            ),
            "relation_targets": len(targets),
            "relation_fetched": relation_fetched,
            "relation_reused": sum(check.get("reused", False) for check in relation_checks),
            "headings_failed": headings_failed,
            "relation_interrupted": interrupted,
            "relation_received": relation_received,
            "relation_parse_failed": relation_parse_failed,
            "relation_failed": relation_failed,
            "relation_not_processed": relation_not_processed,
            "relation_candidates": relation_candidates,
            "structure_files": len(structure_jsons),
            "structure_failed": structure_failed,
        }
    )
    return result


def parse_script_ids(values=(), files=()):
    """--script-idの値と，1行1件の一覧ファイルからscriptIdを重複なく集める．"""
    ids, seen = [], set()

    def add(value):
        script_id = value.strip()
        if not script_id or script_id.startswith("#"):
            return
        if any(char.isspace() for char in script_id) or "/" in script_id or "\\" in script_id:
            raise ValueError("scriptIdの形式を確認できません．")
        if script_id not in seen:
            seen.add(script_id)
            ids.append(script_id)

    for value in values:
        add(value)
    for path in files:
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            add(line)
    return ids


class AuthorizedTransport:
    """人のOAuth認証情報でGoogle APIへGETだけを行う．応答本文は表示しない．

    付与と更新は，既存の書き込み経路と同じAuthorizedSessionに任せる．
    requestsのSessionはスレッド間で共有できないため，スレッドごとに作る．
    """

    def __init__(self, credentials, *, session=None, sleep=time.sleep, clock=time.monotonic):
        self._credentials = credentials
        self._shared = session
        self._local = threading.local()
        self._sessions = [] if session is None else [session]
        self._sleep = sleep
        self._clock = clock

    def begin_target(self):
        """このスレッドで次に調べる対象の，応答を得られない時間を数え始める．"""
        self._local.left = TARGET_SECONDS

    def _session(self):
        if self._shared is not None:
            return self._shared
        if not hasattr(self._local, "session"):
            from google.auth.transport.requests import AuthorizedSession

            self._local.session = AuthorizedSession(self._credentials)
            self._sessions.append(self._local.session)
        return self._local.session

    def get_json(self, url, params):
        from requests.exceptions import ConnectionError, ReadTimeout

        attempt = 0
        while True:
            status, retries, timeout = None, 0, None
            if getattr(self._local, "left", 1) <= 0:
                error = InventoryError("時間がかかりすぎるため，取得をやめました．")
                error.time_limit = True
                raise error
            started = self._clock()
            try:
                response = self._session().get(url, params=params or {}, timeout=TIMEOUT, allow_redirects=False)
            except ReadTimeout as exc:
                # 大きすぎるブックは何度送っても時間切れになる．
                retries, timeout = 1, exc
            except ConnectionError:
                retries = 3
            except Exception:
                # 認証の更新失敗なども，内容を含めずに接続失敗として扱う．
                pass
            else:
                status = response.status_code
                if 200 <= status < 300:
                    if hasattr(self._local, "left"):
                        self.begin_target()
                    try:
                        return response.json()
                    except ValueError:
                        error = InventoryError("Google APIの応答を確認できません．")
                        error.response_received = True
                        raise error from None
                # 429は毎分の割り当てが戻るまで（合計で1分以上）待つ．
                retries = 6 if status == 429 else 3 if status in RETRIABLE else 0
            elapsed = self._clock() - started
            if hasattr(self._local, "left"):
                self._local.left -= elapsed
            if elapsed >= SLOW_SECONDS and status != 429 and url.startswith("https://sheets.googleapis.com/"):
                retries = 0
            if attempt >= retries:
                # 構造の取得は，原因が時間切れなら範囲を分けて取り直す．
                raise InventoryError("Google APIへの接続に失敗しました．", status) from timeout
            self._sleep(retry_delay(attempt, MAX_WAIT, jitter=True))
            attempt += 1

    def close(self):
        for session in self._sessions:
            session.close()


def _ensure_private_dir(path):
    folder = projects.direct(Path(path))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return projects.direct(folder)


def _private_new_path(path):
    try:
        return access._private_file(path)
    except ValueError:
        raise ValueError("保存先を確認できません．") from None


def save_private_text(path, text):
    """トークン用．非公開のステージに書いてから置き換え，リンク先は書き換えない．"""
    path = Path(path)
    _check_private(path)
    if path.is_dir():
        raise ValueError("保存先を確認できません．")
    folder = _ensure_private_dir(path.parent)
    staged = _private_new_path(folder / f".save-{secrets.token_hex(8)}.tmp")

    def publish():
        if path.is_symlink() or path.is_junction():
            path.unlink()
        os.replace(staged, path)

    projects.publish_staged(staged, text.encode("utf-8"), publish, mode=0o600, nofollow=True)


def _scope_set(value):
    if not value:
        return set()
    if isinstance(value, str):
        return set(value.split())
    return set(value)


def _require_scopes(credentials, required):
    # granted_scopesは実際に同意された範囲，scopesは取得時に使った範囲である（google-auth）．
    # granted_scopesがNone（属性なしを含む）場合は，トークン再読込で保存されない，
    # サーバーが範囲を返さない等の省略であるためfallbackするが，明示的な空・部分許可は
    # その範囲どおりに判定し，要求範囲で通過させない．
    granted = getattr(credentials, "granted_scopes", None)
    effective = _scope_set(getattr(credentials, "scopes", None)) if granted is None else _scope_set(granted)
    missing = set(required) - effective
    if missing:
        raise InventoryError(
            "トークンの権限が不足しています（不足: "
            + "，".join(sorted(missing))
            + "）．token.jsonを削除し，再実行して同意し直してください．"
        )


def load_user_credentials(credentials_path, token_path, *, scopes=SCOPES):
    """人のOAuthクライアント設定からログインを取得し，トークンを非公開で保存する．

    認証情報の中身は表示しない．初回はブラウザで人の同意が必要である．
    """
    require_person()
    credentials_path, token_path = Path(credentials_path), Path(token_path)
    required = tuple(scopes)
    try:
        _check_private(credentials_path)
        _check_private(token_path)
    except ValueError:
        raise InventoryError("認証情報とトークンは非公開フォルダに配置してください．") from None
    from google.auth.transport.requests import Request as AuthRequest
    from google.oauth2.credentials import Credentials

    try:
        if token_path.is_symlink() or token_path.is_junction():
            raise ValueError("トークンの保存先を確認できません．")
        needs_save = False
        if token_path.is_file():
            if token_path.stat().st_nlink != 1:
                raise ValueError("トークンの保存先を確認できません．")
            # scopesを渡すとファイルの記録を上書きしてしまうため，記録された範囲で検証する．
            credentials = Credentials.from_authorized_user_file(str(token_path))
        else:
            projects.direct(credentials_path)
            if not credentials_path.is_file():
                raise InventoryError(
                    "OAuthクライアントのJSONがありません．人のGoogleアカウントで用意した"
                    "JSONを，非公開フォルダの credentials.json として配置してください．"
                )
            try:
                from google_auth_oauthlib.flow import InstalledAppFlow
            except ImportError:
                raise InventoryError(
                    "棚卸し用のOAuth依存がありません．リポジトリで "
                    "uv sync --locked --package spsheet-auto --extra inventory を実行してください．"
                ) from None
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), list(required))
            credentials = flow.run_local_server(port=0)
            needs_save = True
        # to_json()は同意範囲を保存せず要求時のscopesだけを書く．検証前に保存すると
        # 再読込時に要求範囲で通過するため，保存は検証後に限る．
        _require_scopes(credentials, required)
        if not credentials.valid and credentials.expired and credentials.refresh_token:
            credentials.refresh(AuthRequest())
            _require_scopes(credentials, required)
            needs_save = True
        if needs_save:
            save_private_text(token_path, credentials.to_json())
    except InventoryError:
        raise
    except Exception:
        raise InventoryError(
            "Googleへのログインを確認できません．credentials.json の形式と配置場所，"
            "ネットワークを確認してください．同意し直す場合は token.json を削除してから再実行してください．"
        ) from None
    return credentials


def default_output_path(now=None):
    generated = now or datetime.now(timezone.utc)
    stamp = generated.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return default_inventory_dir() / f"inventory-{stamp}.json"


def _fresh_default_output_path(now=None):
    return projects.fresh_path(default_output_path(now))


def _preflight_output(output_path, *, explicit):
    """Check the destination before any API enumeration."""

    output_path = Path(output_path)
    _check_private(output_path)
    _private_new_path(output_path)
    if output_path.is_dir() or (explicit and os.path.lexists(output_path)):
        raise ValueError("保存先を確認できません．")
    parent = output_path.parent
    while not os.path.lexists(parent) and parent != parent.parent:
        parent = parent.parent
    if os.path.lexists(parent):
        projects.direct(parent)
        if not parent.is_dir():
            raise ValueError("保存先を確認できません．")
    return output_path


def write_inventory(inventory, output_path):
    """新しいJSONとして保存する．既存ファイルは上書きせず，作成時から非公開にする．"""
    output_path = Path(output_path)
    _check_private(output_path)
    _ensure_private_dir(output_path.parent)
    data = json_bytes(inventory, indent=2) + b"\n"
    projects.write_new(_private_new_path(output_path), data, mode=0o600)
    return output_path


def add_arguments(parser):
    """棚卸しのオプションをparserへ加える．

    認証情報とトークンの既定値はNoneとし，実行時に解決する．
    パーサの構築だけではホームフォルダへ触れないためである．
    """
    parser.add_argument(
        "--folder",
        default=None,
        metavar="URLまたはID",
        help="指定したフォルダとサブフォルダだけを調べ，構造，フォームの設問，GASのソースも非公開フォルダに保存します．"
        "--form-id，--sheet-id，--gas-idとは併用できません．",
    )
    parser.add_argument(
        "--script-id",
        action="append",
        default=[],
        help="Apps Scriptダッシュボードで確認したscriptIdを指定します（複数可）．",
    )
    parser.add_argument(
        "--script-ids-file",
        action="append",
        default=[],
        help="scriptIdを1行1件書いた一覧ファイルを指定します（複数可）．",
    )
    parser.add_argument(
        "--credentials",
        default=None,
        help="OAuthクライアントのJSON（省略時は非公開フォルダの credentials.json．非公開フォルダ内だけ指定できます）．",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="OAuthトークンの保存先（省略時は非公開フォルダの token.json．非公開フォルダ内だけ指定できます）．",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="保存先JSON（非公開フォルダ内だけ指定できます）．省略時は非公開フォルダに日時付きで保存します．",
    )
    parser.add_argument("--without-executions", action="store_true", help="実行指標と実行記録の照合を省略します．")
    parser.add_argument(
        "--relations",
        action="store_true",
        help="Driveのフォームも列挙し，既知scriptIdの親とフォーム・スプレッドシートを照合します．",
    )
    parser.add_argument(
        "--form-id",
        action="append",
        default=[],
        help="関係を調べるフォームIDを指定します（複数可）．--relationsを含みます．",
    )
    parser.add_argument(
        "--sheet-id",
        action="append",
        default=[],
        help="関係を調べるスプレッドシートIDを指定します（複数可）．--relationsを含みます．",
    )
    parser.add_argument(
        "--gas-id",
        action="append",
        default=[],
        help="関係を調べるGASのscriptIdを指定します（複数可）．--script-idとしても照合し，--relationsを含みます．",
    )
    parser.add_argument(
        "--all-forms", action="store_true", help="一覧にあるフォームの関係をすべて調べます．--relationsを含みます．"
    )
    parser.add_argument(
        "--all-sheets",
        action="store_true",
        help="一覧にあるスプレッドシートの関係をすべて調べます．--relationsを含みます．",
    )
    parser.add_argument(
        "--all-gas",
        action="store_true",
        help="指定したscriptIdとDrive上の独立型GASの関係をすべて調べます．--relationsを含みます．",
    )
    parser.add_argument(
        "--structure-json",
        action="append",
        default=[],
        help="オフラインの構造JSONを追加の関連資料として読みます（複数可）．--relationsを含みます．",
    )
    parser.add_argument(
        "--max-targets",
        type=int,
        default=None,
        help="関係を調べる件数の上限を指定します（省略時は上限なし）．--relationsを含みます．",
    )
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="最新の結果と比べ，更新されていないスプレッドシートとGASの関係を引き継ぎます．範囲を指定しなければ，前回と同じ範囲を残りから調べます．",
    )
    parser.add_argument(
        "--candidate-pages",
        type=int,
        default=None,
        metavar="N",
        help="スクリプト候補を先頭からNページだけ取得します（1〜100）．--without-executionsとは併用できません．",
    )
    return parser


def build_parser(prog=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog=prog,
        description="Driveのスプレッドシートと独立型GASを棚卸しし，非公開フォルダに保存します．"
        "通常のセル値とフォームの回答は取得しません．オプションを省略すると対話的に案内します．人だけが実行します．",
    )
    return add_arguments(parser)


def _stdin_isatty():
    import sys

    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except AttributeError, OSError, ValueError:
        return False


def _ask_yes_no(prompt, ask, default):
    import sys

    while True:
        answer = ask(prompt).strip().casefold()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("y または n で入力してください．", file=sys.stderr)


def _prepare_interactive(args, ask):
    """対話の前提確認と入力を受け取り，argsへ反映する．進めなければFalseを返す．"""
    import sys

    folder = default_inventory_dir()
    credentials_path, token_path = Path(args.credentials), Path(args.token)
    print("棚卸しの準備を確認します．")
    print(f"認証情報の配置先　{credentials_path}")
    print(f"トークンの保存先　{token_path}")
    print(f"結果の保存先　　　{folder}（ファイル名は inventory-<日時>.json）")
    if token_path.is_file():
        print("token.json が見つかりました．既存の同意を使います．")
        print("権限が不足する場合は token.json を削除して再実行し，同意し直してください．")
    elif credentials_path.is_file():
        print("credentials.json が見つかりました．実行時にブラウザで同意を求めます．")
    else:
        print("OAuthクライアントのJSONが見つかりません．次の手順で用意してください．")
        print(
            "1. Google Cloudでプロジェクトを作成し，Drive API，Apps Script API，Sheets API，Forms APIを有効にします．"
        )
        print("2. OAuthクライアントID（種類: デスクトップアプリ）を作成し，JSONをダウンロードします．")
        print(f"3. ダウンロードしたJSONを {credentials_path} として配置します．")
        print("4. このコマンドを再実行します．")
        return False
    folder_text = ask("調べるフォルダのURLまたはIDを入力してください（省略するとDrive全体の一覧を作ります）: ").strip()
    try:
        args.folder = parse_folder(folder_text) if folder_text else None
    except ValueError as exc:
        print(f"{exc}ファイルは保存されていません．", file=sys.stderr)
        return False
    typed = ask("照合するscriptIdを入力してください（省略可）．複数ある場合はカンマ区切りで貼り付けてください: ")
    listed = ask("scriptId一覧ファイルのパスを入力してください（省略可．1行に1件）: ")
    try:
        script_ids = parse_script_ids(
            [value.strip() for value in typed.split(",")] if typed.strip() else [],
            [listed.strip()] if listed.strip() else [],
        )
    except OSError, UnicodeDecodeError, ValueError:
        print(
            "scriptIdを確認できませんでした．入力に空白やパス記号が含まれていないか，"
            "一覧ファイルのパスが正しいか確認してください．ファイルは保存されていません．",
            file=sys.stderr,
        )
        return False
    executions = _ask_yes_no(
        "実行状況（実行数・失敗数・最近の実行記録）も照合しますか？"
        "（権限 script.metrics と script.processes が必要です） [Y/n]: ",
        ask,
        True,
    )
    relations = not args.folder and _ask_yes_no(
        "ファイル間の依存関係も調べますか？"
        "（一覧にあるフォーム・スプレッドシート・GASをすべて読むため時間がかかり，内容を読む権限が必要です） [y/N]: ",
        ask,
        False,
    )
    if relations or args.folder:
        args.all_forms = args.all_sheets = args.all_gas = args.reuse = True
    print("次の内容で実行します．")
    print("取得するもの:")
    if args.folder:
        print("- 指定したフォルダとサブフォルダの名前と階層")
    print("- スプレッドシートとスクリプトファイルの一覧（ID，名前，親フォルダ，共有ドライブ，作成・更新時刻）")
    print(f"- 指定したscriptIdの親ID・タイトル・作成/更新時刻（{len(script_ids)}件）")
    if executions:
        print("- 実行状況の集計と最近の実行記録")
    if relations:
        print("- フォームの一覧と回答先，数式と設定式，GASのソース（関係だけを保存し，本文は保存しません）")
        print("  前回の結果があれば，更新されていないスプレッドシートとGASの関係を引き継ぎます．")
    if args.folder:
        print("- 配下のスプレッドシートの構造・数式・見出し，フォームの設問と回答先，GASのソース（本文も保存します）")
        print("  前回の結果があれば，更新されていないスプレッドシートとGASの内容を引き継ぎます．")
    print("取得しないもの:")
    if args.folder:
        print("- 見出しと数式以外のセル値，フォームの回答，ショートカットの参照先")
    else:
        print("- 数式以外のセル値とフォームの回答" if relations else "- セル値とGASのソース")
    if not relations and not args.folder:
        print("- ファイルの内容")
    print("要求する権限:")
    for scope in required_scopes(
        executions,
        relation_scopes=()
        if getattr(args, "max_targets", None) == 0
        else _relation_scopes_needed(
            getattr(args, "form_id", []) or [],
            getattr(args, "sheet_id", []) or [],
            all_forms=getattr(args, "all_forms", False),
            all_sheets=getattr(args, "all_sheets", False),
        ),
    ):
        print(f"- {scope}")
    print(f"保存先: {folder}（既存ファイルは上書きしません）")
    if not _ask_yes_no("この内容で実行しますか？ [y/N]: ", ask, False):
        print("実行を中止しました．ファイルは保存されていません．")
        return False
    args.script_id = script_ids
    args.script_ids_file = []
    args.without_executions = not executions
    return True


def _shown_name(name, stream):
    """名前の制御文字と，表示先の文字コードで書けない文字を「?」に置き換える．"""
    encoding = getattr(stream, "encoding", None) or "utf-8"
    text = "".join(char if char.isprintable() else "?" for char in name)
    return text.encode(encoding, "replace").decode(encoding)


def _progress_printer(stream):
    from spsheet_get.progress import format_seconds

    labels = {
        "spreadsheet": "スプレッドシート",
        "script": "スクリプトファイル",
        "form": "フォーム",
        "folder": "フォルダの中身",
    }

    def show(kind, page, count):
        if kind == "running":
            line = "処理中　" + "，".join(f"{_shown_name(name, stream)}（{format_seconds(sec)}）" for name, sec in page)
        elif kind in labels:
            line = f"{labels[kind]}を列挙しています: {page}ページ，{count}件"
        else:
            line = f"{'関係の調査' if kind == 'relation' else 'scriptIdの照合'} {page}/{count}件が終わりました．"
        # printは改行を別に書くため，並列の表示が混ざる．表示先が閉じても，調査は続けて結果を残す．
        with suppress(OSError, ValueError):
            stream.write(line + "\n")

    return show


_ANY = object()


def _latest_relations(folder=None):
    """同じ範囲（_ANYなら範囲を問わない）を調べ，関係を記録した最新の結果を返す．なければNoneを返す．"""
    from .inventory_results import load_result, result_candidates

    for path in result_candidates():
        try:
            data = load_result(path)
        except InventoryError:
            continue
        lists = ("relationChecks", "spreadsheets", "forms", "scriptFiles", "scriptProjects")
        if not all(isinstance(data.get(key), list) for key in lists):
            continue
        if not all(isinstance(data.get(key), dict) for key in ("source", "summary")):
            continue
        if folder in (_ANY, data["source"].get("folderId")):
            return data
    return None


def _names_scope(args):
    """調べる範囲を指定するオプションがあるかを返す．"""
    names = "folder script_id script_ids_file form_id sheet_id gas_id structure_json candidate_pages relations"
    names += " all_forms all_sheets all_gas"
    return any(getattr(args, name, None) for name in names.split()) or getattr(args, "max_targets", None) is not None


def _resume(args, previous):
    """範囲を指定しない--reuseのために，前回の範囲をargsへ移す．特定できなければFalseを返す．"""
    folder = previous["source"].get("folderId")
    if not folder:
        checked = {
            (check["kind"], check["id"]) for check in previous["relationChecks"] if check["status"] != "candidate"
        }
        listed = {("form", entry["id"]) for entry in previous["forms"]}
        listed |= {("spreadsheet", entry["id"]) for entry in previous["spreadsheets"]}
        listed |= {("script", entry["id"]) for entry in previous["scriptFiles"]}
        # 一部だけを調べた結果から，指定していない対象まで広げない．
        if not listed <= checked or previous["summary"].get("structure_files"):
            return False
    args.folder = folder
    args.script_id = [project["scriptId"] for project in previous["scriptProjects"]]
    args.all_forms = args.all_sheets = args.all_gas = True
    return True


def _had_executions(previous):
    recorded = previous["source"].get("executions")
    if isinstance(recorded, bool):
        return recorded
    # 1.1.0までの結果には選択の記録がない．
    return any(any(project["executions"].values()) for project in previous["scriptProjects"])


def run(args, *, credentials_loader=None, transport_factory=None, now=None, input_fn=None, interactive=False):
    import sys

    require_person()
    folder = default_inventory_dir()
    if not args.credentials:
        args.credentials = str(folder / "credentials.json")
    if not args.token:
        args.token = str(folder / "token.json")
    if interactive:
        ask = input_fn if input_fn is not None else input
        try:
            if not _prepare_interactive(args, ask):
                return 1
        except EOFError:
            print("入力が終了したため，実行を中止しました．ファイルは保存されていません．", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("中止しました．ファイルは保存されていません．", file=sys.stderr)
            return 130
    try:
        args.folder = parse_folder(args.folder) if getattr(args, "folder", None) else None
    except ValueError as exc:
        print(f"{exc}ファイルは保存されていません．", file=sys.stderr)
        return 1
    previous = None
    if getattr(args, "reuse", False):
        resuming = not interactive and not _names_scope(args)
        previous = _latest_relations(_ANY if resuming else args.folder)
        if resuming and (previous is None or not _resume(args, previous)):
            print(
                "前回の範囲を特定できません．フォルダや対象を前回と同じように指定し，--reuse を付けて実行してください．"
                "ファイルは保存されていません．",
                file=sys.stderr,
            )
            return 1
        if resuming:
            print("前回と同じ範囲" + ("（フォルダ）" if args.folder else "（Drive全体）") + "を，残りから調べます．")
        # 前回の同意に含まれない権限を，指定なしに要求しない．
        if (
            previous
            and not interactive
            and not args.without_executions
            and not getattr(args, "candidate_pages", None)
            and not _had_executions(previous)
        ):
            args.without_executions = True
            print("前回と同じく，実行状況は照合しません．照合する場合は --reuse を付けずに実行してください．")
    try:
        script_ids = parse_script_ids(args.script_id, args.script_ids_file)
        form_ids = parse_target_ids(getattr(args, "form_id", []))
        sheet_ids = parse_target_ids(getattr(args, "sheet_id", []))
        gas_ids = parse_target_ids(getattr(args, "gas_id", []))
        max_targets = _valid_max_targets(getattr(args, "max_targets", None))
        candidate_pages = _valid_candidate_pages(getattr(args, "candidate_pages", None))
        if candidate_pages is not None and getattr(args, "without_executions", False):
            raise ValueError("候補の取得は実行状況の照合と併用してください．")
    except OSError, UnicodeDecodeError, ValueError:
        print(
            "scriptIdを確認できませんでした．各行が1件のIDになっているか，"
            "一覧ファイルのパスが正しいか確認してください．ファイルは保存されていません．",
            file=sys.stderr,
        )
        return 1
    if args.folder and (form_ids or sheet_ids or gas_ids):
        print(f"{FOLDER_TARGETS}ファイルは保存されていません．", file=sys.stderr)
        return 1
    for gas_id in gas_ids:
        if gas_id not in script_ids:
            script_ids.append(gas_id)
    all_forms = bool(args.folder or getattr(args, "all_forms", False))
    all_sheets = bool(args.folder or getattr(args, "all_sheets", False))
    all_gas = bool(args.folder or getattr(args, "all_gas", False))
    structure_jsons = list(getattr(args, "structure_json", []) or [])
    relations_enabled = bool(
        getattr(args, "relations", False)
        or form_ids
        or sheet_ids
        or gas_ids
        or all_forms
        or all_sheets
        or all_gas
        or structure_jsons
        or max_targets is not None
    )
    # --max-targets 0 では詳細取得を一切行わないため，フォーム・シートの
    # 詳細読み取り権限は同意範囲に含めない．GASの基本権限（script.projects）
    # はscriptId照合に，実行状況の権限は実行照合に引き続き使うため残す．
    relation_scopes = (
        _relation_scopes_needed(form_ids, sheet_ids, all_forms=all_forms, all_sheets=all_sheets)
        if relations_enabled and max_targets != 0
        else ()
    )
    explicit_output = args.output is not None
    try:
        output_path = _preflight_output(
            Path(args.output) if explicit_output else _fresh_default_output_path(now), explicit=explicit_output
        )
    except OSError, ValueError:
        print(
            "棚卸しの結果を保存できませんでした．保存先は非公開フォルダ配下で，"
            "既存ファイルでない必要があります．保存先とフォルダの権限を確認してください．",
            file=sys.stderr,
        )
        return 1
    try:
        credentials = (credentials_loader or load_user_credentials)(
            args.credentials,
            args.token,
            scopes=required_scopes(not args.without_executions, relation_scopes=relation_scopes),
        )
    except InventoryError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print(
            "Googleへのログインを確認できません．credentials.json と token.json の配置と"
            "フォルダの権限を確認してください．",
            file=sys.stderr,
        )
        return 1
    transport = transport_factory(credentials) if transport_factory else AuthorizedTransport(credentials)
    progress = None
    if interactive:
        progress = _progress_printer(sys.stdout)
    elif sys.stderr.isatty():
        progress = _progress_printer(sys.stderr)
    try:
        inventory = collect_inventory(
            transport,
            script_ids,
            executions=not args.without_executions,
            now=now,
            progress=progress,
            relations=relations_enabled,
            form_ids=form_ids,
            sheet_ids=sheet_ids,
            gas_ids=gas_ids,
            all_forms=all_forms,
            all_sheets=all_sheets,
            all_gas=all_gas,
            structure_jsons=structure_jsons,
            max_targets=max_targets,
            candidate_pages=candidate_pages,
            previous=previous if relations_enabled else None,
            workers=1 if transport_factory else WORKERS,
            folder=args.folder,
        )
    except InventoryError as exc:
        status = f"（HTTP {exc.status}）" if exc.status else ""
        print(
            f"棚卸しを完了できませんでした{status}．ファイルは保存されていません．"
            "Drive APIとApps Script APIが有効か，対象ファイルへのアクセス権があるか確認してください．",
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print("中止しました．ファイルは保存されていません．", file=sys.stderr)
        return 130
    finally:
        close = getattr(transport, "close", None)
        if close is not None:
            close()
    try:
        for _ in range(100):
            try:
                write_inventory(inventory, output_path)
                break
            except FileExistsError:
                if explicit_output:
                    print(
                        "棚卸しの結果を保存できませんでした．保存先に既存のファイルがあります．"
                        "別の名前を指定してください．",
                        file=sys.stderr,
                    )
                    return 1
                output_path = _fresh_default_output_path(now)
            except OSError, ValueError:
                print("棚卸しの結果を保存できませんでした．保存先とフォルダの権限を確認してください．", file=sys.stderr)
                return 1
        else:
            print("棚卸しの結果を保存できませんでした．保存先とフォルダの権限を確認してください．", file=sys.stderr)
            return 1
    except KeyboardInterrupt:
        print("中止しました．結果ファイルは保存されていません．", file=sys.stderr)
        return 130
    summary = inventory["summary"]
    print(
        f"棚卸しを保存しました．スプレッドシート {summary['spreadsheets']}件，"
        f"Drive上のスクリプトファイル {summary['script_files']}件，"
        f"照合したscriptId {summary['script_projects_fetched']}件"
        f"（失敗 {summary['script_projects_failed']}件）．"
    )
    if relations_enabled:
        print(
            f"フォーム {summary.get('forms', 0)}件，関連 {summary.get('relations', 0)}件，"
            f"関係を調べた対象 {summary.get('relation_fetched', 0)}件，引き継いだ対象 {summary.get('relation_reused', 0)}件"
            f"（失敗 {summary.get('relation_failed', 0)}件，"
            f"未処理 {summary.get('relation_not_processed', 0)}件）．"
        )
    if args.folder:
        print(
            f"フォルダ {summary['folders']}件，参照先を調べていないショートカット {summary['shortcuts']}件，"
            f"フォルダの外のscriptId {summary['script_ids_outside_folder']}件（対象外）．"
        )
    print(f"保存先　{output_path}")
    if args.folder:
        print("AIに渡す場合は，spsheet-auto inventory-share --project '案件名' で内容を確認します．")
    if summary.get("incomplete_search"):
        print("警告：Driveの検索が未完了（incompleteSearch）のため，一覧は部分的な可能性があります．", file=sys.stderr)
    execution_failed = bool(summary.get("execution_metric_failures") or summary.get("execution_process_failures"))
    if execution_failed:
        print("警告：実行状況の一部を取得できませんでした．取得できた結果は保存しています．", file=sys.stderr)
    relation_partial = bool(
        summary.get("relation_failed") or summary.get("structure_failed") or summary.get("relation_not_processed")
    )
    if relation_partial:
        print("警告：一部の対象で関係を調べられませんでした．取得できた結果は保存しています．", file=sys.stderr)
    if summary.get("headings_failed"):
        print(
            f"警告：{summary['headings_failed']}件のスプレッドシートで見出しを取り直せませんでした．"
            "構造と関係は前回の結果を使います．--reuse を付けて再実行すると，見出しを取り直します．",
            file=sys.stderr,
        )
    candidates_partial = bool(summary.get("script_candidates_failed"))
    if candidates_partial:
        print("警告：スクリプト候補の取得が完了しませんでした．取得できた結果は保存しています．", file=sys.stderr)
    if summary.get("relation_interrupted"):
        print("関係の調査を中断しました．--reuse を付けて再実行すると，残りから続けられます．", file=sys.stderr)
        return 130
    if summary.get("relation_failed"):
        print("--reuse を付けて再実行すると，調べられなかった対象を取得し直します．", file=sys.stderr)
    return (
        1
        if (
            summary["script_projects_failed"]
            or summary.get("incomplete_search")
            or execution_failed
            or relation_partial
            or summary.get("headings_failed")
            or candidates_partial
        )
        else 0
    )


def main(argv=None, *, credentials_loader=None, transport_factory=None, now=None, input_fn=None):
    import sys

    tail = list(sys.argv[1:] if argv is None else argv)
    # 対話は正規コマンド（spsheet-auto inventory）が端末で有効化する．
    # モジュールを直接実行する従来の使い方では，引数なしは既定値で実行する．
    interactive = not tail and input_fn is not None
    return run(
        build_parser().parse_args(tail),
        credentials_loader=credentials_loader,
        transport_factory=transport_factory,
        now=now,
        input_fn=input_fn,
        interactive=interactive,
    )


if __name__ == "__main__":
    raise SystemExit(main())
