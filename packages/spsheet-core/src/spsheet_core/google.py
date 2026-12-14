"""Google clients for approved requests and human-only direct commands."""
import os
from pathlib import Path
import random
import time

import gspread
from gspread.exceptions import APIError
from gspread.http_client import HTTPClient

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


def rejected_status(exc):
    """The HTTP status of a write that Sheets answered with a client error, else None.

    batchUpdate is atomic: a 4xx answer means no request in the batch was applied.
    5xx answers, 499 (cancelled), timeouts and broken connections leave the outcome unknown.
    """
    # Use the HTTP status line, not the code inside the body, which may be missing or unparsable.
    response = getattr(exc, "response", None) if isinstance(exc, APIError) else None
    code = getattr(response, "status_code", None)
    return code if type(code) is int and 400 <= code < 499 else None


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
    http.set_timeout(TIMEOUT)
    return http
