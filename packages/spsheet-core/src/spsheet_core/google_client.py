"""gspread names used by google.py. Loading gspread takes about 0.3 s, so only connecting code imports this."""

import time

import gspread  # noqa: F401 - read as google.gspread
from gspread.exceptions import APIError
from gspread.http_client import HTTPClient

from .google import MAX_WAIT, RETRIES, TRANSIENT, retry_delay


class RetryingReader(HTTPClient):
    """Retry rate limits and transient server errors with capped exponential backoff."""

    sleep = staticmethod(time.sleep)

    def request(self, *args, **kwargs):
        for attempt in range(RETRIES + 1):
            try:
                return super().request(*args, **kwargs)
            except APIError as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                code = status if type(status) is int else exc.code
                if code not in TRANSIENT or attempt == RETRIES:
                    raise
            self.sleep(retry_delay(attempt + 1, MAX_WAIT, jitter=True))
