"""Receipts report a checked copy for this intent, never a bare selection."""

import pytest

from workbench.access import Conflict
from workbench.execution.retention import collect
from workbench.resources.protection import summary

from .test_versions import upload


def test_receipt_selection_and_project_boundary(site):
    ref = site.call("PUT", "uploads/input", upload(b"example"))
    site.stage("input", b"example")
    site.call("POST", "uploads/input/commit")
    path = "versions/input/protection?enabled="
    with site.db.session() as db:

        def current():
            return summary(db, site.project)["versions"][0]

        assert current()["state"] == "pending"
        assert not summary(db, site.project + "2")["versions"]
        db.execute(
            """INSERT INTO protection_checks VALUES (%s,'input',0,%s,'first',now(),NULL)""",
            (site.project, ref["sha256"]),
        )
        site.call("PUT", path + "true")
        assert current()["state"] == "protected"
        site.call("PUT", path + "false")
        assert current()["state"] == "unprotected"
        site.call("PUT", path + "true")
        assert current()["state"] == "pending"
        db.execute("UPDATE versions SET available=false WHERE project=%s", (site.project,))
        assert current()["state"] == "incomplete"


def test_persistent_collection_fence_and_reopening(site):
    with site.db.session() as db:
        db.execute("UPDATE recovery_state SET operation='backup'")
        try:
            with pytest.raises(Conflict, match="suspended"):
                collect(site.registry, site.project, site.tokens["owner"], "absent")
        finally:
            db.execute("UPDATE recovery_state SET operation=NULL")
        import psycopg

        with pytest.raises(psycopg.errors.RaiseException, match="restoration"), db.transaction():
            db.execute("UPDATE admission SET mode='closed'")
            db.execute("UPDATE recovery_state SET hold='restoring'")
            db.execute("UPDATE admission SET mode='open'")


def test_prior_writer_reselection_and_delete_blocked(site):
    import psycopg

    site.call("PUT", "uploads/old", upload(b"old"))
    site.stage("old", b"old")
    site.call("POST", "uploads/old/commit")
    with site.db.session() as db:
        for choice in (False, True):
            db.execute(
                "UPDATE versions SET protected=%s WHERE project=%s AND id='old'",
                (choice, site.project),
            )
        assert (
            db.execute(
                "SELECT protection_epoch FROM versions WHERE project=%s AND id='old'",
                (site.project,),
            ).fetchone()["protection_epoch"]
            == 2
        )
        with pytest.raises(psycopg.errors.RaiseException, match="suspended"), db.transaction():
            db.execute("UPDATE recovery_state SET operation='older-client'")
            db.execute(
                "UPDATE versions SET state='deleting' WHERE project=%s AND id='old'",
                (site.project,),
            )


def test_closed_initialization_and_open_upgrade_refusal(site):
    from uuid import uuid4

    from psycopg import sql

    from workbench.storage.database import Database

    schema = "isolated_" + uuid4().hex
    with site.db.session() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    database = Database(site.db.dsn + " options=-csearch_path=" + schema)
    database.initialize(closed=True)
    database.initialize(closed=True)
    with database.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        db.execute("UPDATE admission SET mode='open'")
    with pytest.raises(RuntimeError, match="drain"):
        database.initialize(closed=True)
    with database.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "open"
