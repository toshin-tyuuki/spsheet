"""Create a fresh synthetic CLI workspace and a separate private home per test."""

import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import as_person  # noqa: F401
from spsheet_core import access, outcome, projects, receiver


def text_request(payload):
    """A business request in this version's envelope, answered with display text."""
    return {"schema": outcome.SCHEMA, "request_ref": "R-" + "0" * 32, "payload": payload, "text": True}


class OfflineProject(unittest.TestCase):
    project_name = "demo"

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.folder / "private"
        workspace = self.folder / "workspace"
        workspace.mkdir()
        self.enterContext(chdir(workspace))
        self.enterContext(patch.object(access, "home", return_value=self.home))
        self.warning = self.enterContext(patch.object(access.protection, "warning", return_value=None))
        self.enterContext(patch.object(receiver, "enabled", return_value=False))
        self.project = projects.project(self.project_name, create=True)
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))

    def history(self, factory=access.Store):
        """Open an independent connection. A second call models a separate client."""
        self.home.mkdir(exist_ok=True)
        store = factory(self.home / "history.sqlite")
        self.addCleanup(store.db.close)
        return store

    def result(self, status, *private):
        """Consume one machine result; check both output streams before reuse."""
        text, diagnostics = self.out.getvalue(), self.err.getvalue()
        self.assertEqual(len(text.splitlines()), 1)
        data = json.loads(text)
        self.assertEqual(data["status"], status)
        self.assertRegex(data["request_ref"], r"^R-[0-9a-f]{32}$")
        self.assertIn(data["request_ref"], diagnostics)
        self.assertEqual((data["phase"], data["retryability"]), ("terminal", "never_same_attempt"))
        for value in (str(self.folder), "private-canary", *private):
            self.assertNotIn(value, text + diagnostics)
        for stream in (self.out, self.err):
            stream.seek(0)
            stream.truncate()
        return data
