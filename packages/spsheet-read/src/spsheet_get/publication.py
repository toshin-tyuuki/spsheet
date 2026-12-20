"""Local disclosure fence. The committed intent survives a process or DB failure."""
import json
import os
import sqlite3

from spsheet_core import outcome, projects
from . import cell_exports


class Publication:
    def __init__(self, store, attempt, project, scope):
        self.store = store
        self.attempt = attempt
        self.project = project
        self.scope = scope
        self.phase = "PREPARED"
        self.visible = False
        self.exposure_started = False
        self.ref = None
        self.basis = {}
        self.check = None
        root = projects.project(project.name)
        if not project.samefile(root):
            raise ValueError("案件が一致しません．")
        self.identity = root.stat()

    def _validate(self, path):
        root = projects.project(self.project.name)
        if not os.path.samestat(root.stat(), self.identity):
            raise ValueError("案件が変わりました．")
        relative = path.absolute().relative_to(root.absolute())
        parts = relative.parts
        if self.scope == "gas":
            if len(parts) != 4 or parts[0] != "sources" or parts[2] != "releases":
                raise ValueError("共有した版の配置が不正です．")
        elif len(parts) != 2 or parts[0] != ("data" if self.scope == "structure" else "shared"):
            raise ValueError("保存先が不正です．")
        for part in parts:
            root = projects.direct(root / projects.component(part))
        return relative.as_posix()

    def __call__(self, path, digest, expose):
        locator = self._validate(path)
        ref = dict(project=self.project.name, scope=self.scope, locator=locator, sha256=digest)
        outcome.validate_public_artifact_ref(ref)
        parent = path.parent.stat()
        project_id = cell_exports.gas_project_id(self.project)
        db = self.store.db
        # Persist before entering the fence. A crash anywhere up to receipt commit
        # leaves an unresolved intent, never permission to publish a second time.
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO publication_intents VALUES (?,?,?,?,?,?,?,?)",
                       (self.attempt, project_id, self.project.name, self.scope, locator, digest,
                        json.dumps(self.basis, sort_keys=True), "PENDING"))
            if db.execute("UPDATE attempts SET state='VISIBLE_UNCONFIRMED',effect='possibly_visible' "
                          "WHERE attempt_id=? AND state='PREPARED'", (self.attempt,)).rowcount != 1:
                raise sqlite3.IntegrityError("stale publication attempt")
        self.phase = "VISIBLE_UNCONFIRMED"
        with db:
            db.execute("BEGIN IMMEDIATE")
            if self._validate(path) != locator or not os.path.samestat(path.parent.stat(), parent):
                raise ValueError("共有先が変わりました．")
            if os.path.lexists(path):
                raise FileExistsError
            self.check()
            self.exposure_started = True
            try:
                expose()
            except FileExistsError:
                # Atomic no-replace operations explicitly refused a collision.
                self.exposure_started = False
                raise
            self.visible = True
        self.ref = ref

    def complete(self, state, effect):
        db = self.store.db
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("UPDATE attempts SET state=?,effect=? WHERE attempt_id=? AND state=?",
                          (state, effect, self.attempt, self.phase)).rowcount != 1:
                raise sqlite3.OperationalError("stale publication result")
            if self.phase == "VISIBLE_UNCONFIRMED":
                receipt = "CONFIRMED" if state == "PUBLISHED" else "PENDING" if self.visible else "ABORTED"
                if db.execute("UPDATE publication_intents SET state=? WHERE attempt_id=? AND state='PENDING'",
                              (receipt, self.attempt)).rowcount != 1:
                    raise sqlite3.OperationalError("missing publication intent")
