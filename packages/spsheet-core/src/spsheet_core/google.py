"""Google clients for approved requests and human-only direct commands."""

import json
import os
import random
from pathlib import Path

READONLY = "https://www.googleapis.com/auth/spreadsheets.readonly"
EDIT = "https://www.googleapis.com/auth/spreadsheets"
# Sheets stops processing a request after 180 seconds; wait a little longer for its answer.
TIMEOUT = (10, 200)
RETRIES = 5
MAX_WAIT = 64
# 503, 504 and timeouts are left to the caller: a range too large to finish is split instead.
TRANSIENT = {429, 500, 502}
NO_RESPONSE = frozenset(
    {
        "updateBorders",
        "deleteSheet",
        "updateSheetProperties",
        "appendDimension",
        "insertDimension",
        "deleteDimension",
        "moveDimension",
        "sortRange",
        "appendCells",
        "updateCells",
        "repeatCell",
        "addConditionalFormatRule",
        "setDataValidation",
        "updateNamedRange",
        "deleteNamedRange",
        "updateChartSpec",
        "deleteEmbeddedObject",
        "updateSpreadsheetProperties",
        "updateDimensionProperties",
        "autoResizeDimensions",
        "mergeCells",
        "unmergeCells",
        "updateBanding",
        "deleteBanding",
        "updateDimensionGroup",
        "deleteProtectedRange",
    }
)


def sheet_id(props):
    # Numeric protobuf defaults may be omitted. Only callers with independently
    # validated workbook / title / grid context use this value.
    value = props.get("sheetId", 0) if isinstance(props, dict) else None
    return value if type(value) is int and value >= 0 else None


def grid_error_status(exc):
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "resp", None), "status", None)
    if status is None:
        status = getattr(exc, "code", None)
    return status


def is_grid_timeout(exc):
    pending = [exc]
    seen = set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, TimeoutError) or any(
            cls.__name__ in {"Timeout", "ReadTimeout", "ConnectTimeout"} for cls in type(item).__mro__
        ):
            return True
        pending.extend(cause for cause in (item.__cause__, item.__context__) if cause is not None)
    return False


def is_splittable_grid_error(exc):
    """A read too large to finish in time: retry it as smaller requests."""
    return grid_error_status(exc) in (503, 504) or is_grid_timeout(exc)


def metadata_sheets(response, book_id):
    if not isinstance(response, dict) or response.get("spreadsheetId") != book_id:
        raise ValueError("metadata response book does not match request")
    sheets = response.get("sheets", [])
    if not isinstance(sheets, list):
        raise ValueError("invalid metadata sheets")
    ids, titles, normalized = set(), set(), []
    for sheet in sheets:
        props = sheet.get("properties") if isinstance(sheet, dict) else None
        gid = sheet_id(props)
        title = props.get("title") if isinstance(props, dict) else None
        if gid is None or gid in ids or not isinstance(title, str) or not title or title in titles:
            raise ValueError("metadata sheet identity is not unique")
        ids.add(gid)
        titles.add(title)
        normalized.append(sheet if "sheetId" in props else sheet | {"properties": props | {"sheetId": gid}})
    return normalized


def retry_delay(attempt, cap, *, jitter=False):
    """Seconds to wait before retry ``attempt``: 2**attempt (plus random jitter), capped."""
    return min(2**attempt + (random.random() if jitter else 0), cap)


def __getattr__(name):
    if name in ("gspread", "APIError", "HTTPClient", "RetryingReader"):
        from . import google_client

        return getattr(google_client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Answers given before anything runs: a request that fails validation (400), authentication (401),
# permission (403), an unknown spreadsheet (404) or quota (429). batchUpdate applies nothing then.
# Anything else is unknown: 408 can come from a proxy after the request reached Sheets, 409 (ABORTED)
# and 499 (CANCELLED) can end a request already running, and 5xx answers say nothing about the outcome.
NOT_APPLIED = frozenset({400, 401, 403, 404, 429})


def rejected_status(exc):
    """The HTTP status of a write that Sheets refused before applying anything, else None."""
    from .google_client import APIError

    # Use the HTTP status line, not the code inside the body, which may be missing or unparsable.
    response = getattr(exc, "response", None) if isinstance(exc, APIError) else None
    code = getattr(response, "status_code", None)
    return code if type(code) is int and code in NOT_APPLIED else None


def batch_update_bytes(http, spreadsheet_id, body):
    """Send the reviewed UTF-8 JSON body once and accept only a complete matching ACK."""
    from gspread.http_client import SPREADSHEET_BATCH_UPDATE_URL

    from .google_client import APIError

    expected = json.loads(body)
    response = http.session.request(
        method="post",
        url=SPREADSHEET_BATCH_UPDATE_URL % spreadsheet_id,
        data=body,
        headers={"Content-Type": "application/json"},
        timeout=http.timeout,
        allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        raise APIError(response)
    try:
        result = response.json()
    except ValueError, TypeError:
        raise RuntimeError("送信結果を確認できません．") from None
    if (
        not isinstance(result, dict)
        or result.get("spreadsheetId") != spreadsheet_id
        or not isinstance(result.get("replies"), list)
        or len(result["replies"]) != len(expected["requests"])
        or not all(
            _matches_batch_reply(request, reply) for request, reply in zip(expected["requests"], result["replies"])
        )
    ):
        raise RuntimeError("送信結果を確認できません．")
    return result


def _matches_batch_reply(request, reply):
    if not isinstance(request, dict) or len(request) != 1 or not isinstance(reply, dict):
        return False
    request_type, body = next(iter(request.items()))
    if not isinstance(body, dict):
        return False
    if request_type == "addSheet":
        response = reply.get("addSheet")
        properties = response.get("properties") if isinstance(response, dict) else None
        requested = body.get("properties")
        expected = requested.get("sheetId") if isinstance(requested, dict) else None
        return (
            set(reply) == {"addSheet"}
            and isinstance(properties, dict)
            and type(expected) is int
            and type(properties.get("sheetId")) is int
            and properties["sheetId"] == expected
        )
    if request_type == "duplicateSheet":
        response = reply.get("duplicateSheet")
        properties = response.get("properties") if isinstance(response, dict) else None
        requested = body
        expected_id, expected_title = requested.get("newSheetId"), requested.get("newSheetName")
        return (
            set(reply) == {"duplicateSheet"}
            and isinstance(properties, dict)
            and type(expected_id) is int
            and type(properties.get("sheetId")) is int
            and properties["sheetId"] == expected_id
            and isinstance(expected_title, str)
            and properties.get("title") == expected_title
        )
    if request_type == "addNamedRange":
        response = reply.get("addNamedRange")
        named = response.get("namedRange") if isinstance(response, dict) else None
        expected = body.get("namedRange")
        if not isinstance(expected, dict):
            return False
        return (
            set(reply) == {"addNamedRange"}
            and isinstance(named, dict)
            and isinstance(named.get("namedRangeId"), str)
            and bool(named["namedRangeId"])
            and named.get("name") == expected.get("name")
        )
    if request_type == "addChart":
        response = reply.get("addChart")
        chart = response.get("chart") if isinstance(response, dict) else None
        return set(reply) == {"addChart"} and isinstance(chart, dict) and type(chart.get("chartId")) is int
    if request_type in ("addBanding", "addProtectedRange"):
        # The ID is an integer in the response BandedRange (a bool is
        # not an integer here, and 0 is a valid ID). updateBanding and
        # deleteBanding reply with an empty object (see NO_RESPONSE).
        response = reply.get(request_type)
        key = {"addBanding": "bandedRange", "addProtectedRange": "protectedRange"}[request_type]
        added = response.get(key) if isinstance(response, dict) else None
        return (
            set(reply) == {request_type}
            and isinstance(response, dict)
            and set(response) == {key}
            and isinstance(added, dict)
            and type(added.get(key + "Id")) is int
        )
    if request_type in ("addDimensionGroup", "deleteDimensionGroup"):
        response = reply.get(request_type)
        if set(reply) != {request_type} or not isinstance(response, dict) or not set(response) <= {"dimensionGroups"}:
            return False
        # An omitted dimensionGroups differs from an explicit null: deleting
        # the last group may omit the now-empty repeated field, but a null
        # is not a valid repeated field.
        if "dimensionGroups" not in response:
            return request_type == "deleteDimensionGroup"
        groups = response["dimensionGroups"]
        if not isinstance(groups, list) or (request_type == "addDimensionGroup" and not groups):
            return False

        def valid_group(group):
            if not isinstance(group, dict) or not set(group) <= {"range", "depth", "collapsed"}:
                return False
            span = group.get("range")
            # sheetId and startIndex may be omitted at their zero defaults.
            if (
                not isinstance(span, dict)
                or not set(span) <= {"sheetId", "dimension", "startIndex", "endIndex"}
                or span.get("dimension") not in ("ROWS", "COLUMNS")
                or type(span.get("sheetId", 0)) is not int
                or span.get("sheetId", 0) < 0
                or type(span.get("startIndex", 0)) is not int
                or span.get("startIndex", 0) < 0
                or type(span.get("endIndex")) is not int
                or span["endIndex"] <= span.get("startIndex", 0)
                or type(group.get("depth")) is not int
                or group["depth"] < 1
                or ("collapsed" in group and type(group["collapsed"]) is not bool)
            ):
                return False
            return True

        return all(valid_group(group) for group in groups)
    if request_type in ("updateConditionalFormatRule", "deleteConditionalFormatRule"):
        result = reply.get(request_type)
        if set(reply) != {request_type} or not isinstance(result, dict):
            return False
        if request_type == "deleteConditionalFormatRule":
            return isinstance(result.get("rule"), dict) and bool(result["rule"])
        index = result.get("newIndex", 0)
        expected = body.get("index")
        return (
            type(index) is int
            and type(expected) is int
            and index == expected
            and "oldIndex" not in result
            and all(isinstance(result.get(k), dict) and result[k] for k in ("newRule", "oldRule"))
        )
    if request_type == "updateEmbeddedObjectPosition":
        # Reply is {position: EmbeddedObjectPosition}, not an empty object:
        # the OverlayPosition parts named by fields must come back as asked.
        response = reply.get(request_type)
        position = response.get("position") if isinstance(response, dict) else None
        new_position = body.get("newPosition")
        overlay = new_position.get("overlayPosition") if isinstance(new_position, dict) else None
        if (
            set(reply) != {request_type}
            or not isinstance(response, dict)
            or set(response) != {"position"}
            or not isinstance(position, dict)
            or not set(position) <= {"sheetId", "newSheet", "overlayPosition"}
            or position.get("newSheet")
            or ("newSheet" in position and type(position["newSheet"]) is not bool)
            or not isinstance(overlay, dict)
            or not overlay
        ):
            return False
        reply_overlay = position.get("overlayPosition")
        fields = body.get("fields")
        if (
            not isinstance(reply_overlay, dict)
            or not reply_overlay
            or not set(reply_overlay) <= {"anchorCell", "offsetXPixels", "offsetYPixels", "widthPixels", "heightPixels"}
            or (
                "anchorCell" in reply_overlay
                and (
                    not isinstance(reply_overlay["anchorCell"], dict)
                    or not set(reply_overlay["anchorCell"]) <= {"sheetId", "rowIndex", "columnIndex"}
                    or any(type(value) is not int for value in reply_overlay["anchorCell"].values())
                )
            )
            or any(type(value) is not int for key, value in reply_overlay.items() if key != "anchorCell")
            or not isinstance(fields, str)
            or not fields
        ):
            return False
        names = fields.split(",")
        if len(set(names)) != len(names) or set(names) != set(overlay):
            return False
        for name in names:
            if name not in reply_overlay:
                return False
            expected, actual = overlay[name], reply_overlay[name]
            if name == "anchorCell":
                if (
                    not isinstance(expected, dict)
                    or not isinstance(actual, dict)
                    or not set(actual) <= {"sheetId", "rowIndex", "columnIndex"}
                ):
                    return False
                # Zero-valued GridCoordinate fields may be omitted in JSON.
                if any(
                    type(actual.get(key, 0)) is not int
                    or type(expected.get(key, 0)) is not int
                    or actual.get(key, 0) != expected.get(key, 0)
                    for key in ("sheetId", "rowIndex", "columnIndex")
                ):
                    return False
            elif type(expected) is not int or type(actual) is not int or actual != expected:
                return False
        anchor = overlay.get("anchorCell")
        return "sheetId" not in position or (
            type(position["sheetId"]) is int
            and (not isinstance(anchor, dict) or position["sheetId"] == anchor.get("sheetId", 0))
        )
    return request_type in NO_RESPONSE and not reply


def prepare_write(http, spreadsheet_id):
    """Complete any necessary credential refresh before reserving dispatch."""
    from google.auth.transport.requests import Request
    from gspread.http_client import SPREADSHEET_BATCH_UPDATE_URL

    from .google_client import HTTPClient

    if isinstance(http, HTTPClient):
        http.auth.before_request(Request(), "POST", SPREADSHEET_BATCH_UPDATE_URL % spreadsheet_id, {})


def require_local():
    if "SPSHEET_RECEIVER" in os.environ:
        raise RuntimeError("受信側でのみ接続できます．")


def inventory_sign_in():
    """The sign-in the person saved with `spsheet-auto inventory`, if it is complete and may read spreadsheets."""
    from .access import _private_file, home
    from .projects import direct

    try:
        folder = direct(home() / "inventory")
        saved = json.loads(_private_file(folder / "token.json").read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(saved, dict) or not isinstance(saved.get("scopes"), list) or READONLY not in saved["scopes"]:
        return None
    required = (saved.get(key) for key in ("client_id", "client_secret", "refresh_token"))
    return saved if all(isinstance(value, str) and value for value in required) else None


def reader():
    require_local()
    from .google_client import RetryingReader, gspread

    client = gspread.service_account(scopes=[READONLY], http_client=RetryingReader)
    client.http_client.set_timeout(TIMEOUT)
    return client


def signed_in_reader(saved):
    """Read with the person's own sign-in (inventory_sign_in). Only for one request, after the person approved it."""
    require_local()
    from google.oauth2.credentials import Credentials

    from .google_client import RetryingReader, gspread

    credentials = Credentials.from_authorized_user_info(saved, [READONLY])
    client = gspread.authorize(credentials, http_client=RetryingReader)
    client.http_client.set_timeout(TIMEOUT)
    return client


def writer():
    # Never retried: a write whose answer was lost may already be applied.
    require_local()
    filename = os.environ.get("SPSHEET_WRITE_KEY")
    if filename is not None and not Path(filename).is_absolute():
        raise ValueError("書き込み用の鍵には絶対パスを指定してください．")
    from google.auth.transport.requests import AuthorizedSession

    from .google_client import gspread

    options = {} if filename is None else {"filename": filename}
    http = gspread.service_account(scopes=[EDIT], **options).http_client
    http.session.close()
    http.session = AuthorizedSession(http.auth, max_refresh_attempts=0)
    http.set_timeout(TIMEOUT)
    return http
