"""Google clients for approved requests and human-only direct commands."""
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


def reader():
    client = gspread.service_account(scopes=[READONLY], http_client=RetryingReader)
    client.http_client.set_timeout(TIMEOUT)
    return client


def writer():
    # Never retried: a write whose answer was lost may already be applied.
    http = gspread.service_account(scopes=[EDIT]).http_client
    http.set_timeout(TIMEOUT)
    return http
