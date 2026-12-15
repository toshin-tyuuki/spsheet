"""Public result vocabulary. Private display text never enters the wire projection."""
from contextvars import ContextVar
import json
import re
import secrets
import sys

SCHEMA = "spsheet.result/1"
request_ref = ContextVar("request_ref", default=None)
current = ContextVar("current", default=None)
# Exit code, effect. Unknown status is a protocol error, never a success.
RESULTS = {
    "proposal_saved": (0, "none"), "applied": (0, "applied"),
    "applied_subset": (0, "applied"), "no_change": (0, "none"),
    "gas_candidate_exported": (0, "exported"), "artifact_released": (0, "published"),
    "verified": (0, "none"), "duplicate": (1, "none"), "declined": (1, "none"),
    "rejected": (1, "none"), "unsupported": (1, "none"), "invalid": (2, "none"),
    "unknown": (3, "unknown"), "applied_unrecorded": (3, "applied"),
    "exported_unrecorded": (3, "exported"), "published_unrecorded": (3, "published"),
    "publication_unknown": (3, "possibly_visible"), "busy": (4, "none"),
}


READ_ONLY = {"verified", "artifact_released", "published_unrecorded", "publication_unknown"}
WRITE_ONLY = {"proposal_saved", "applied", "applied_subset", "no_change", "gas_candidate_exported",
              "applied_unrecorded", "exported_unrecorded", "duplicate"}


class Outcome(str):
    """Keep v1 display compatibility while carrying an independent verdict."""
    def __new__(cls, status, message="", *, selected_count=0, unselected_count=0,
                grant_result="unchanged", attempt_id=None, backend=None, release_handle=None):
        self = super().__new__(cls, message)
        self.code, self.effect = RESULTS[status]
        if grant_result not in ("unchanged", "saved", "conflict", "failed"):
            raise ValueError
        if any(type(n) is not int or n < 0 for n in (selected_count, unselected_count)):
            raise ValueError
        self.status, self.grant_result = status, grant_result
        self.selected_count, self.unselected_count = selected_count, unselected_count
        if release_handle is not None and (status not in ("verified", "artifact_released")
                or not isinstance(release_handle, str) or not re.fullmatch("rel-[0-9a-f]{32}", release_handle)):
            raise ValueError
        self.release_handle = release_handle
        self.attempt_id, self.backend = attempt_id, backend
        return self

    def project(self, command, ref):
        if not isinstance(ref, str) or not re.fullmatch("R-[0-9a-f]{32}", ref):
            raise ValueError
        if command not in ("read", "write") or self.status in (WRITE_ONLY if command == "read" else READ_ONLY):
            raise ValueError
        reconcile = self.code == 3 or self.status == "duplicate"
        action = "ask_human_reconcile" if reconcile else "none" if not self.code else "ask_human_review"
        if self.status == "unsupported":
            action = "update_receiver"
        return dict(schema=SCHEMA, command=command, request_ref=ref, status=self.status,
                    phase="terminal", effect=self.effect, history="unverified" if reconcile else
                    "recorded" if self.effect != "none" else "not_asserted",
                    retryability="never_same_attempt", safe_next=action,
                    selected_count=self.selected_count, unselected_count=self.unselected_count,
                    grant_result=self.grant_result,
                    **({"release_handle": self.release_handle} if self.release_handle else {}))


def finish(result):
    current.set(result)
    return result.code


def resolved(code):
    result = current.get()
    if result is not None and result.code == code:
        return result
    return Outcome({1: "rejected", 2: "invalid", 4: "busy"}.get(code, "unknown"))


def json_requested(argv):
    options = argv[:argv.index("--")] if "--" in argv else argv
    return not {"-h", "--help"}.intersection(options) and any(
        option in ("--result-format", "--result-format=json") for option in options)


def run_json(command, invoke):
    from contextlib import redirect_stdout, redirect_stderr
    from io import StringIO
    ref = "R-" + secrets.token_hex(16)
    token = request_ref.set(ref)
    previous = current.set(None)
    try:
        print(ref, file=sys.stderr, flush=True)
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            try:
                result = resolved(invoke())
            except SystemExit as exc:
                result = resolved(exc.code)
            except (Exception, KeyboardInterrupt):
                result = Outcome("unknown")
        print(json.dumps(result.project(command, ref), separators=(",", ":")))
        return result.code
    finally:
        current.reset(previous)
        request_ref.reset(token)
