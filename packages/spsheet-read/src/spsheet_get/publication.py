"""Local disclosure fence. The committed intent survives a process or DB failure."""

import hashlib
import json
import os
import sqlite3

from spsheet_core import outcome, projects

from . import cell_exports


def _settled_state(path, digest):
    """(attempt state, effect, receipt) the filesystem facts prove, or None.

    A matching regular file at the locator is visible to the AI side, so the
    share happened. No file means nothing became visible. Anything else
    (a link, a directory, different bytes, no access) proves nothing either way.
    """
    try:
        if projects.missing(path):
            return ("ABORTED_PRE_SEND", "none", "ABORTED")
        if not path.is_file():
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() != digest:
        return None
    return ("PUBLISHED", "published", "CONFIRMED")


def _reconcile_intent(db, root, identity, attempt_id, scope, locator, digest):
    try:
        outcome.validate_public_artifact_ref(dict(project=root.name, scope=scope, locator=locator, sha256=digest))
        folder_name, filename = locator.split("/")
        folder = projects.direct(root / projects.component(folder_name))
        path = projects.direct(folder / projects.component(filename))
    except ValueError:
        return
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT scope,locator,digest FROM publication_intents "
                "WHERE attempt_id=? AND project_id=? AND state='PENDING'",
                (attempt_id, identity),
            ).fetchone()
            settled = _settled_state(path, digest) if row == (scope, locator, digest) else None
            if (
                settled
                and settled[2] == "ABORTED"
                and scope in ("cells", "header")
                and cell_exports.recorded(identity, locator, digest)
            ):
                # The receipt was written after the file appeared: it was removed later, not unpublished.
                settled = ("PUBLISHED", "published", "CONFIRMED")
            if settled is not None:
                current = db.execute("SELECT state,effect FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                if current == ("HISTORY_PENDING", "published"):
                    # Placement was already established (only the index save
                    # failed); a later deletion must not rewrite it as never
                    # published. Confirm only on the same bytes still present.
                    if settled[2] != "CONFIRMED":
                        settled = None
                elif current is None or current[0] != "VISIBLE_UNCONFIRMED":
                    settled = None
            if settled is not None:
                state, effect, receipt = settled
                if (
                    db.execute(
                        "UPDATE attempts SET state=?,effect=? "
                        "WHERE attempt_id=? AND state IN ('VISIBLE_UNCONFIRMED','HISTORY_PENDING')",
                        (state, effect, attempt_id),
                    ).rowcount
                    != 1
                ):
                    raise sqlite3.OperationalError("stale publication attempt")
                if (
                    db.execute(
                        "UPDATE publication_intents SET state=? "
                        "WHERE attempt_id=? AND state='PENDING' AND scope=? AND locator=? AND digest=?",
                        (receipt, attempt_id, scope, locator, digest),
                    ).rowcount
                    != 1
                ):
                    raise sqlite3.OperationalError("missing publication intent")
    except OSError, ValueError, sqlite3.Error:
        pass  # Left pending for the next share to reconcile.


def reconcile_pending(store, project):
    """Settle this project's unresolved cell/header/structure shares.

    A share whose completion recording failed (the file was placed but
    ``complete`` could not commit, or the process stopped) leaves the intent
    PENDING and the attempt VISIBLE_UNCONFIRMED. A structure share whose
    pseudonym index save failed after placement instead settles its attempt
    as HISTORY_PENDING with the intent still PENDING and effect ``published``;
    that attempt state is accepted here too, but only a file with the same
    bytes still at the locator confirms it -- a missing or different file
    leaves it pending instead of rewriting the established placement as
    never published. Settling only judges the placed bytes at the locator:
    it never retries or presumes the index save, so an index failure neither
    blocks nor is hidden by confirming the publication itself. Otherwise the
    filesystem at the recorded locator decides the outcome with no human
    judgement: matching bytes confirm it, no file aborts it as never
    published unless its completed share is registered, and anything
    undecidable is left untouched. GAS generations
    keep their own reconcile in spsheet_get.gas, so gas intents are never
    touched here. Best effort:
    an unregistered project or a busy database simply settles nothing.
    """
    db = store.db
    if db.in_transaction:
        return
    try:
        identity = cell_exports.gas_project_id(project, create=False)
        root = projects.project(project.name)
        rows = db.execute(
            "SELECT attempt_id,scope,locator,digest FROM publication_intents "
            "WHERE project_id=? AND state='PENDING' AND scope IN ('cells','header','structure')",
            (identity,),
        ).fetchall()
    except ValueError, OSError, sqlite3.Error:
        return
    for attempt_id, scope, locator, digest in rows:
        _reconcile_intent(db, root, identity, attempt_id, scope, locator, digest)
    # The cell registry's pending_cells rows settle against the intents
    # above: a share interrupted after its file was placed but before its
    # releases row committed is completed here, and a share interrupted
    # before placement frees its pending name.
    cell_exports.reconcile_pending_cells(store, project)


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
        self.signed_in = False  # the person approved reading with their own Google sign-in
        self.check = None
        root = projects.project(project.name)
        if not project.samefile(root):
            raise ValueError("案件が一致しません．")
        self.identity = root.stat()
        # Starting a share in this project first settles any share an earlier
        # interrupted completion left unresolved.
        reconcile_pending(store, project)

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
            db.execute(
                "INSERT INTO publication_intents VALUES (?,?,?,?,?,?,?,?)",
                (
                    self.attempt,
                    project_id,
                    self.project.name,
                    self.scope,
                    locator,
                    digest,
                    json.dumps(self.basis, sort_keys=True),
                    "PENDING",
                ),
            )
            if (
                db.execute(
                    "UPDATE attempts SET state='VISIBLE_UNCONFIRMED',effect='possibly_visible' "
                    "WHERE attempt_id=? AND state='PREPARED'",
                    (self.attempt,),
                ).rowcount
                != 1
            ):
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
            if (
                db.execute(
                    "UPDATE attempts SET state=?,effect=? WHERE attempt_id=? AND state=?",
                    (state, effect, self.attempt, self.phase),
                ).rowcount
                != 1
            ):
                raise sqlite3.OperationalError("stale publication result")
            if self.phase == "VISIBLE_UNCONFIRMED":
                receipt = "CONFIRMED" if state == "PUBLISHED" else "PENDING" if self.visible else "ABORTED"
                if (
                    db.execute(
                        "UPDATE publication_intents SET state=? WHERE attempt_id=? AND state='PENDING'",
                        (receipt, self.attempt),
                    ).rowcount
                    != 1
                ):
                    raise sqlite3.OperationalError("missing publication intent")
