"""人のGoogleログインで，スプレッドシートと独立型GASの棚卸しを記録する．

検出する情報（ID，名前，親フォルダや共有ドライブ，更新時刻）と，内容の開示
（セル値やGASのソース）は分離する．このスクリプトは内容を取得しない．
結果は実行ユーザーの非公開フォルダ（既定は ~/.spsheet-auto/inventory/）に
保存し，AIには渡さない．実行は人だけが行い，実行前フックも拒否する．
"""
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
import json
import os
import secrets
import time

from spsheet_core import access, projects

DRIVE_BASE = "https://www.googleapis.com/drive/v3"
SCRIPT_BASE = "https://script.googleapis.com/v1"
SPREADSHEET_MIME = "application/vnd.google-apps.spreadsheet"
SCRIPT_MIME = "application/vnd.google-apps.script"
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


def required_scopes(executions=True):
    return SCOPES if executions else BASE_SCOPES
FORMAT_VERSION = 1
RETRIABLE = {429, 500, 502, 503, 504}
MAX_PAGES = 10000


class InventoryError(RuntimeError):
    """棚卸しを続けられない問題．HTTPステータスが分かれば保持する．"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def default_inventory_dir():
    return access.home() / "inventory"


def _check_private(path):
    """保存先が非公開フォルダ配下か確認する．リンク先も解決して判定する．"""
    base = default_inventory_dir().resolve()
    target = Path(path).resolve()
    if target != base and base not in target.parents:
        raise ValueError("保存先は非公開フォルダにしてください．")
    return target


def _text(value):
    return value if isinstance(value, str) and value else None


def _texts(value):
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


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


def enumerate_drive_files(transport, mime_type):
    """共有ドライブを含めて該当ファイルをページ順に列挙する．"""
    files, by_id, skipped, duplicates, incomplete = [], {}, 0, 0, False
    token = None
    for _ in range(MAX_PAGES):
        params = {
            "q": f"mimeType = '{mime_type}' and trashed = false",
            "pageSize": "1000",
            "fields": ("nextPageToken,incompleteSearch,files(id,name,mimeType,parents,driveId,"
                       "createdTime,modifiedTime,trashed)"),
            "corpora": "allDrives",
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
        }
        if token:
            params["pageToken"] = token
        page = transport.get_json(f"{DRIVE_BASE}/files", params)
        if not isinstance(page, dict) or not isinstance(page.get("files", []), list):
            raise InventoryError("Driveの応答を確認できません．")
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
        token = _text(page.get("nextPageToken"))
        if not token:
            break
    else:
        raise InventoryError("Driveのページ数が多すぎます．")
    files.sort(key=lambda entry: (entry["name"].casefold(), entry["id"]))
    return files, {"skipped": skipped, "duplicates": duplicates,
                   "incomplete_search": incomplete}


def _metric_total(entries):
    total, latest = 0, None
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        try:
            total += int(entry.get("value"))
        except (TypeError, ValueError):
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
        raw = transport.get_json(
            f"{SCRIPT_BASE}/projects/{quote(script_id, safe='')}", {})
    except InventoryError as exc:
        return {
            "scriptId": script_id, "title": None, "parentId": None,
            "createTime": None, "updateTime": None, "status": "failed",
            "error": _failure("projects.get", exc.status),
            "executions": {"metrics": None, "processes": None},
        }
    if not isinstance(raw, dict) or raw.get("scriptId") != script_id:
        return {
            "scriptId": script_id, "title": None, "parentId": None,
            "createTime": None, "updateTime": None, "status": "failed",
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
    if not executions:
        return record
    try:
        raw_metrics = transport.get_json(
            f"{SCRIPT_BASE}/projects/{quote(script_id, safe='')}/metrics",
            {"metricsGranularity": "DAILY"})
        record["executions"]["metrics"] = summarize_metrics(raw_metrics)
    except InventoryError as exc:
        record["executions"]["metrics"] = {
            "error": _failure("projects.getMetrics", exc.status)}
    try:
        raw_processes = transport.get_json(
            f"{SCRIPT_BASE}/processes:listScriptProcesses",
            {"scriptId": script_id, "pageSize": "50"})
        record["executions"]["processes"] = summarize_processes(raw_processes)
    except InventoryError as exc:
        record["executions"]["processes"] = {
            "error": _failure("processes.listScriptProcesses", exc.status)}
    return record


def collect_inventory(transport, script_ids, *, executions=True, now=None):
    """Driveの列挙と，指定されたscriptIdの照合をまとめる．内容は取得しない．"""
    spreadsheets, sheet_stats = enumerate_drive_files(transport, SPREADSHEET_MIME)
    script_files, script_stats = enumerate_drive_files(transport, SCRIPT_MIME)
    sheets_by_id = {entry["id"]: entry for entry in spreadsheets}
    files_by_id = {entry["id"]: entry for entry in script_files}
    projects = []
    for script_id in script_ids:
        project = fetch_script_project(transport, script_id, executions=executions)
        parent_id = project["parentId"]
        project["parentKind"] = (
            "bound" if parent_id else "standalone" if project["status"] == "ok" else "unknown")
        project["parentSpreadsheet"] = sheets_by_id.get(parent_id) if parent_id else None
        project["driveFile"] = files_by_id.get(script_id)
        projects.append(project)
    supplied = set(script_ids)
    fetched = [project for project in projects if project["status"] == "ok"]
    incomplete_search = sheet_stats["incomplete_search"] or script_stats["incomplete_search"]
    generated = now or datetime.now(timezone.utc)
    return {
        "format_version": FORMAT_VERSION,
        "generated_at": generated.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": {
            "driveCorpora": "allDrives",
            "incompleteSearch": incomplete_search,
            "contentFetched": False,
            "note": "ID，名前，親，共有ドライブと更新時刻だけを記録します．セル値とソースは取得しません．",
        },
        "spreadsheets": spreadsheets,
        "scriptFiles": script_files,
        "scriptProjects": projects,
        "summary": {
            "spreadsheets": len(spreadsheets),
            "script_files": len(script_files),
            "script_ids_requested": len(script_ids),
            "script_projects_fetched": len(fetched),
            "script_projects_failed": len(projects) - len(fetched),
            "bound_script_projects": sum(
                1 for project in fetched if project["parentKind"] == "bound"),
            "standalone_script_projects": sum(
                1 for project in fetched if project["parentKind"] == "standalone"),
            "bound_to_enumerated_spreadsheet": sum(
                1 for project in fetched if project["parentSpreadsheet"] is not None),
            "bound_to_other_parent": sum(
                1 for project in fetched
                if project["parentId"] and project["parentSpreadsheet"] is None),
            "execution_metric_failures": sum(
                1 for project in projects
                if _execution_error(project["executions"]["metrics"])),
            "execution_process_failures": sum(
                1 for project in projects
                if _execution_error(project["executions"]["processes"])),
            # 指定されなかったDrive上のスクリプトファイル．ダッシュボードで
            # scriptIdを確認して再実行すると，親IDと実行状況も照合できます．
            "script_files_without_project": sum(
                1 for entry in script_files if entry["id"] not in supplied),
            "skipped_drive_entries": sheet_stats["skipped"] + script_stats["skipped"],
            "duplicate_drive_entries": sheet_stats["duplicates"] + script_stats["duplicates"],
            "incomplete_search": incomplete_search,
        },
    }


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
    """

    def __init__(self, credentials, *, session=None, timeout=30, retries=3, sleep=time.sleep):
        if session is None:
            from google.auth.transport.requests import AuthorizedSession
            session = AuthorizedSession(credentials)
        self._session = session
        self._timeout = timeout
        self._retries = retries
        self._sleep = sleep

    def get_json(self, url, params):
        from requests.exceptions import ConnectionError, RequestException, Timeout
        for attempt in range(self._retries + 1):
            try:
                response = self._session.get(
                    url, params=params or {}, timeout=self._timeout, allow_redirects=False)
            except (ConnectionError, Timeout):
                if attempt < self._retries:
                    self._sleep(min(2 ** attempt, 8))
                    continue
                raise InventoryError("Google APIへの接続に失敗しました．") from None
            except RequestException:
                raise InventoryError("Google APIへの接続に失敗しました．") from None
            except Exception:
                # 認証の更新失敗なども，内容を含めずに接続失敗として扱う．
                raise InventoryError("Google APIへの接続に失敗しました．") from None
            status = response.status_code
            if 200 <= status < 300:
                try:
                    return response.json()
                except ValueError:
                    raise InventoryError("Google APIの応答を確認できません．") from None
            if status in RETRIABLE and attempt < self._retries:
                self._sleep(min(2 ** attempt, 8))
                continue
            raise InventoryError("Google APIへの接続に失敗しました．", status)
        raise InventoryError("Google APIへの接続に失敗しました．")  # pragma: no cover

    def close(self):
        close = getattr(self._session, "close", None)
        if close is not None:
            close()


def _ensure_private_dir(path):
    folder = projects.direct(Path(path))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return projects.direct(folder)


def _private_new_path(path):
    try:
        return access._private_file(path)
    except ValueError:
        raise ValueError("保存先を確認できません．") from None


def _open_private_new(path):
    """リンク先を追わず，0600で新しいファイルだけを作る．"""

    def opener(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)

    return open(_private_new_path(path), "xb", opener=opener)


def save_private_text(path, text):
    """トークン用．非公開のステージに書いてから置き換え，リンク先は書き換えない．"""
    path = Path(path)
    _check_private(path)
    if path.is_dir():
        raise ValueError("保存先を確認できません．")
    folder = _ensure_private_dir(path.parent)
    staged = folder / f".save-{secrets.token_hex(8)}.tmp"
    try:
        with _open_private_new(staged) as out:
            out.write(text.encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
        if path.is_symlink() or path.is_junction():
            path.unlink()
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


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
    effective = (_scope_set(getattr(credentials, "scopes", None)) if granted is None
                 else _scope_set(granted))
    if not set(required) <= effective:
        raise InventoryError(
            "トークンの権限が不足しています．トークンを削除し，人だけで再実行してください．")


def load_user_credentials(credentials_path, token_path, *, scopes=SCOPES):
    """人のOAuthクライアント設定からログインを取得し，トークンを非公開で保存する．

    認証情報の中身は表示しない．初回はブラウザで人の同意が必要である．
    """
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
                    "JSONを，非公開フォルダの credentials.json として配置してください．")
            try:
                from google_auth_oauthlib.flow import InstalledAppFlow
            except ImportError:
                raise InventoryError(
                    "棚卸し用のOAuth依存がありません．リポジトリで "
                    "uv sync --locked --extra inventory を実行してください．") from None
            flow = InstalledAppFlow.from_client_secrets_file(
                str(credentials_path), list(required))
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
        raise InventoryError("Googleへのログインを確認できません．") from None
    return credentials


def default_output_path(now=None):
    generated = now or datetime.now(timezone.utc)
    stamp = generated.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return default_inventory_dir() / f"inventory-{stamp}.json"


def _fresh_default_output_path(now=None):
    path = default_output_path(now)
    stem, suffix = path.stem, path.suffix
    counter = 1
    while os.path.lexists(path):
        counter += 1
        path = path.with_name(f"{stem}-{counter}{suffix}")
    return path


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
    data = (json.dumps(inventory, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    projects.write_new(_private_new_path(output_path), data, mode=0o600)
    return output_path


def build_parser():
    import argparse
    folder = default_inventory_dir()
    parser = argparse.ArgumentParser(
        description="Driveのスプレッドシートと独立型GASを棚卸しし，非公開フォルダに保存します．"
                    "セル値とGASのソースは取得しません．人だけが実行します．")
    parser.add_argument("--script-id", action="append", default=[],
                        help="Apps Scriptダッシュボードで確認したscriptIdを指定します（複数可）．")
    parser.add_argument("--script-ids-file", action="append", default=[],
                        help="scriptIdを1行1件書いた一覧ファイルを指定します（複数可）．")
    parser.add_argument("--credentials", default=str(folder / "credentials.json"),
                        help="OAuthクライアントのJSON（非公開フォルダ内だけ指定できます）．")
    parser.add_argument("--token", default=str(folder / "token.json"),
                        help="OAuthトークンの保存先（非公開フォルダ内だけ指定できます）．")
    parser.add_argument("--output", default=None,
                        help="保存先JSON（非公開フォルダ内だけ指定できます）．"
                             "省略時は非公開フォルダに日時付きで保存します．")
    parser.add_argument("--without-executions", action="store_true",
                        help="実行指標と実行記録の照合を省略します．")
    return parser


def main(argv=None, *, credentials_loader=None, transport_factory=None, now=None):
    args = build_parser().parse_args(argv)
    import sys
    try:
        script_ids = parse_script_ids(args.script_id, args.script_ids_file)
    except (OSError, UnicodeDecodeError, ValueError):
        print("scriptIdの一覧を確認できません．", file=sys.stderr)
        return 1
    explicit_output = args.output is not None
    try:
        output_path = _preflight_output(
            Path(args.output) if explicit_output else _fresh_default_output_path(now),
            explicit=explicit_output)
    except (OSError, ValueError):
        print("棚卸しの結果を保存できませんでした．", file=sys.stderr)
        return 1
    try:
        credentials = (credentials_loader or load_user_credentials)(
            args.credentials, args.token,
            scopes=required_scopes(not args.without_executions))
    except InventoryError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print("Googleへのログインを確認できません．", file=sys.stderr)
        return 1
    transport = transport_factory(credentials) if transport_factory else AuthorizedTransport(credentials)
    try:
        inventory = collect_inventory(
            transport, script_ids, executions=not args.without_executions, now=now)
    except InventoryError:
        print("棚卸しを完了できませんでした．ファイルは保存されていません．", file=sys.stderr)
        return 1
    finally:
        close = getattr(transport, "close", None)
        if close is not None:
            close()
    for _ in range(100):
        try:
            write_inventory(inventory, output_path)
            break
        except FileExistsError:
            if explicit_output:
                print("棚卸しの結果を保存できませんでした．", file=sys.stderr)
                return 1
            output_path = _fresh_default_output_path(now)
        except (OSError, ValueError):
            print("棚卸しの結果を保存できませんでした．", file=sys.stderr)
            return 1
    else:
        print("棚卸しの結果を保存できませんでした．", file=sys.stderr)
        return 1
    summary = inventory["summary"]
    print(f"棚卸しを保存しました．スプレッドシート {summary['spreadsheets']}件，"
          f"Drive上のスクリプトファイル {summary['script_files']}件，"
          f"照合したscriptId {summary['script_projects_fetched']}件"
          f"（失敗 {summary['script_projects_failed']}件）．")
    print(f"保存先　{output_path}")
    if summary.get("incomplete_search"):
        print("警告：Driveの検索が未完了（incompleteSearch）のため，一覧は部分的な可能性があります．",
              file=sys.stderr)
    execution_failed = bool(summary.get("execution_metric_failures")
                            or summary.get("execution_process_failures"))
    if execution_failed:
        print("警告：実行状況の一部を取得できませんでした．取得できた結果は保存しています．",
              file=sys.stderr)
    return 1 if (summary["script_projects_failed"] or summary.get("incomplete_search")
                 or execution_failed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
