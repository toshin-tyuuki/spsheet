"""Google clients for approved requests and human-only direct commands."""
import os
import json
from pathlib import Path
import random
import time

import gspread
from google.auth.transport.requests import AuthorizedSession, Request
from gspread.exceptions import APIError
from gspread.http_client import HTTPClient, SPREADSHEET_BATCH_UPDATE_URL

READONLY = "https://www.googleapis.com/auth/spreadsheets.readonly"
EDIT = "https://www.googleapis.com/auth/spreadsheets"
# Sheets stops processing a request after 180 seconds; wait a little longer for its answer.
TIMEOUT = (10, 200)
RETRIES = 5
MAX_WAIT = 64
# 503, 504 and timeouts are left to the caller: a range too large to finish is split instead.
TRANSIENT = {429, 500, 502}


class RetryingReader(HTTPClient):
    """Retry rate limits and transient server errors with capped exponential backoff."""
    sleep = staticmethod(time.sleep)

    def request(self, *args, **kwargs):
        for attempt in range(RETRIES + 1):
            try:
                return super().request(*args, **kwargs)
            except APIError as exc:
                if exc.code not in TRANSIENT or attempt == RETRIES:
                    raise
            self.sleep(min(2 ** (attempt + 1) + random.random(), MAX_WAIT))


# Answers given before anything runs: a request that fails validation (400), authentication (401),
# permission (403), an unknown spreadsheet (404) or quota (429). batchUpdate applies nothing then.
# Anything else is unknown: 408 can come from a proxy after the request reached Sheets, 409 (ABORTED)
# and 499 (CANCELLED) can end a request already running, and 5xx answers say nothing about the outcome.
NOT_APPLIED = frozenset({400, 401, 403, 404, 429})


def rejected_status(exc):
    """The HTTP status of a write that Sheets refused before applying anything, else None."""
    # Use the HTTP status line, not the code inside the body, which may be missing or unparsable.
    response = getattr(exc, "response", None) if isinstance(exc, APIError) else None
    code = getattr(response, "status_code", None)
    return code if type(code) is int and code in NOT_APPLIED else None


def batch_update_bytes(http, spreadsheet_id, body):
    """Send the reviewed UTF-8 JSON body once and accept only a complete matching ACK."""
    expected = json.loads(body)
    response = http.session.request(
        method="post", url=SPREADSHEET_BATCH_UPDATE_URL % spreadsheet_id,
        data=body, headers={"Content-Type": "application/json"},
        timeout=http.timeout, allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        raise APIError(response)
    try:
        result = response.json()
    except (ValueError, TypeError):
        raise RuntimeError("送信結果を確認できません．") from None
    if (not isinstance(result, dict) or result.get("spreadsheetId") != spreadsheet_id
            or not isinstance(result.get("replies"), list)
            or len(result["replies"]) != len(expected["requests"])
            or not all(isinstance(reply, dict) for reply in result["replies"])):
        raise RuntimeError("送信結果を確認できません．")
    return result


def prepare_write(http, spreadsheet_id):
    """Complete any necessary credential refresh before reserving dispatch."""
    if isinstance(http, HTTPClient):
        http.auth.before_request(Request(), "POST", SPREADSHEET_BATCH_UPDATE_URL % spreadsheet_id, {})


def require_local():
    if "SPSHEET_RECEIVER" in os.environ:
        raise RuntimeError("受信側でのみ接続できます．")


def reader():
    require_local()
    client = gspread.service_account(scopes=[READONLY], http_client=RetryingReader)
    client.http_client.set_timeout(TIMEOUT)
    return client


def writer():
    # Never retried: a write whose answer was lost may already be applied.
    require_local()
    filename = os.environ.get("SPSHEET_WRITE_KEY")
    if filename is not None and not Path(filename).is_absolute():
        raise ValueError("書き込み用の鍵には絶対パスを指定してください．")
    options = {} if filename is None else {"filename": filename}
    http = gspread.service_account(scopes=[EDIT], **options).http_client
    http.session.close()
    http.session = AuthorizedSession(http.auth, max_refresh_attempts=0)
    http.set_timeout(TIMEOUT)
    return http
