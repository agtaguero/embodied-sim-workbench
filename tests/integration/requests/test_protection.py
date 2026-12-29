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
