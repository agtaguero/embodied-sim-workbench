"""Receipts report a checked copy for this intent, never a bare selection."""

import pytest
from botocore.exceptions import EndpointConnectionError

from workbench.access import Conflict, Denied
from workbench.execution import retention
from workbench.execution.retention import collect
from workbench.resources.protection import summary
from workbench.storage.objects import object_key

from .test_versions import age, upload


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


@pytest.mark.parametrize("mode", ["closed", "draining", "backup", "finish", "retry"])
def test_collection_outbox_stays_fixed_during_maintenance(site, monkeypatch, mode):
    site.call("PUT", "uploads/item", upload(b"retained"))
    site.stage("item", b"retained")
    site.call("POST", "uploads/item/commit")
    with site.db.session() as db:

        def pending():
            return db.execute(
                "SELECT due,reason FROM collection WHERE project=%s", (site.project,)
            ).fetchone()

        if mode != "retry":
            db.execute(
                "UPDATE versions SET grant_until=now()-interval '1 hour' WHERE project=%s",
                (site.project,),
            )
        retention.schedule(db, site.project, site.tokens["owner"], "item")
        before = pending()
        assert before and before["reason"] is None

        def enter():
            if mode == "backup":
                db.execute("UPDATE recovery_state SET operation='backup'")
            else:
                db.execute(
                    "UPDATE admission SET mode=%s",
                    ("draining" if mode == "draining" else "closed",),
                )

        def after_collection(*args, **kwargs):
            try:
                return collect(*args, **kwargs)
            finally:
                # The object operation has released its own session lock.
                enter()

        try:
            with monkeypatch.context() as patch:
                if mode in ("finish", "retry"):
                    patch.setattr(retention, "collect", after_collection)
                else:
                    enter()
                    patch.setattr(retention, "collect", lambda *a, **kw: pytest.fail("new work"))
                assert not retention.sweep(site.registry)
                assert pending() == before
        finally:
            db.execute("UPDATE recovery_state SET operation=NULL")
            db.execute("UPDATE admission SET mode='open'")
            db.execute(
                "UPDATE versions SET grant_until=now()-interval '1 hour' WHERE project=%s",
                (site.project,),
            )
            # Isolate this project even when demonstrating the original bug.
            db.execute(
                "UPDATE collection SET due=clock_timestamp() WHERE project=%s", (site.project,)
            )
            if pending():
                assert retention.sweep(site.registry)
            assert not pending()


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


@pytest.fixture
def item(site):
    data = b"only release on explicit owner request"
    asset = upload(data)
    ref = site.call("PUT", "uploads/item", asset)
    site.stage("item", data)
    site.call("POST", "uploads/item/commit")
    age(site, "item")
    with site.db.session() as db:
        try:
            yield db, ref["sha256"], asset.manifest
        finally:
            db.execute("UPDATE recovery_state SET operation=NULL")
            db.execute("UPDATE admission SET mode='open'")
            db.execute("DELETE FROM collection WHERE project=%s", (site.project,))


def hidden(site, manifest):
    row = site.call("GET", "versions/item")
    assert row["state"] == "hidden" and row["available"]
    key = object_key(site.project, "item", manifest.digest(), 0)
    assert site.objects.read(key, manifest.members[0])


@pytest.mark.parametrize("pause", ["queued", "closed", "backup", "crash"])
def test_staging_cleanup_cannot_become_release(site, item, monkeypatch, pause):
    db, _, manifest = item
    retention.schedule(db, site.project, site.tokens["owner"], "item")

    def before_ack(*args, **kwargs):
        assert collect(*args, **kwargs) == "ready"
        if pause == "crash":
            raise SystemExit
        if pause == "closed":
            db.execute("UPDATE admission SET mode='closed'")
        else:
            db.execute("UPDATE recovery_state SET operation='backup'")

    if pause != "queued":
        with monkeypatch.context() as patch:
            patch.setattr(retention, "collect", before_ack)
            if pause == "crash":
                with pytest.raises(SystemExit):
                    retention.sweep(site.registry)
            else:
                assert not retention.sweep(site.registry)
        db.execute("UPDATE recovery_state SET operation=NULL")
        db.execute("UPDATE admission SET mode='open'")
    site.call("PUT", "versions/item/protection?enabled=false")
    site.call("DELETE", "versions/item")
    assert retention.sweep(site.registry)
    hidden(site, manifest)
    assert not db.execute("SELECT 1 FROM collection WHERE project=%s", (site.project,)).fetchone()


def test_queue_binds_hidden_release_to_the_current_owner_decision(site, item):
    db, sha, manifest = item
    owner = site.tokens["owner"]
    with pytest.raises(Conflict):
        retention.schedule(db, site.project, owner, "item", release=sha)
    site.call("PUT", "versions/item/protection?enabled=false")
    site.call("DELETE", "versions/item")
    with pytest.raises(Denied):
        retention.schedule(db, site.project, site.tokens["reader"], "item")
    for options in ({}, dict(release="0" * 64), dict(release=sha, discard=True)):
        with pytest.raises(Conflict):
            retention.schedule(db, site.project, owner, "item", **options)
    retention.schedule(db, site.project, owner, "item", release=sha)
    site.call("PUT", "versions/item/protection?enabled=true")
    site.call("PUT", "versions/item/protection?enabled=false")
    assert retention.sweep(site.registry)
    hidden(site, manifest)
    retention.schedule(db, site.project, owner, "item", release=sha)
    assert retention.sweep(site.registry)
    assert site.call("GET", "versions/item")["state"] == "released"
    with pytest.raises(Conflict):
        retention.schedule(db, site.project, owner, "item", release="0" * 64)
    retention.schedule(db, site.project, owner, "item", release=sha)
    assert retention.sweep(site.registry)


@pytest.mark.parametrize("replace", ["before", "same-due", "after"])
def test_replaced_queue_entry_is_not_executed_or_acknowledged(site, item, monkeypatch, replace):
    db, sha, manifest = item
    owner = site.tokens["owner"]
    site.call("PUT", "versions/item/protection?enabled=false")
    site.call("DELETE", "versions/item")
    retention.schedule(db, site.project, owner, "item", release=sha)

    def change():
        update = "due=due+interval '1 hour'" if replace == "before" else "requested_by='new'"
        db.execute("UPDATE collection SET " + update + " WHERE project=%s", (site.project,))

    def race(*args, **kwargs):
        if replace == "after":
            result = collect(*args, **kwargs)
            change()
            return result
        change()
        return collect(*args, **kwargs)

    monkeypatch.setattr(retention, "collect", race)
    retention.sweep(site.registry)
    if replace != "after":
        hidden(site, manifest)
    else:
        assert site.call("GET", "versions/item")["state"] == "released"
    assert db.execute("SELECT 1 FROM collection WHERE project=%s", (site.project,)).fetchone()


def test_release_survives_a_lost_delete_response(site, item, monkeypatch):
    db, sha, _ = item
    owner = site.tokens["owner"]
    site.call("PUT", "versions/item/protection?enabled=false")
    site.call("DELETE", "versions/item")
    retention.schedule(db, site.project, owner, "item", release=sha)
    original = site.objects.publisher.delete_object

    def lost(**kwargs):
        original(**kwargs)
        raise EndpointConnectionError(endpoint_url="lost response")

    with monkeypatch.context() as patch:
        patch.setattr(site.objects.publisher, "delete_object", lost)
        assert retention.sweep(site.registry)
    assert site.call("GET", "versions/item")["state"] == "deleting"
    for options in (dict(release="0" * 64), dict(discard=True), {}):
        with pytest.raises(Conflict):
            retention.schedule(db, site.project, owner, "item", **options)
    row = db.execute(
        """SELECT release_epoch, reason, due>clock_timestamp() AS deferred
            FROM collection WHERE project=%s""",
        (site.project,),
    ).fetchone()
    assert row["release_epoch"] is not None and row["deferred"]
    assert row["reason"] == "EndpointConnectionError"
    db.execute("UPDATE collection SET due=now() WHERE project=%s", (site.project,))
    assert retention.sweep(site.registry)
    assert site.call("GET", "versions/item")["state"] == "released"


@pytest.fixture
def reserved(site):
    data = b"publish may win before discard"
    asset = upload(data)
    site.call("PUT", "uploads/item", asset)
    site.stage("item", data)
    site.call("PUT", "versions/item/collection?discard=true", code=202)
    with site.db.session() as db:
        try:
            yield db, asset.manifest
        finally:
            db.execute("DELETE FROM collection WHERE project=%s", (site.project,))


@pytest.mark.parametrize("hide", [False, True])
def test_discard_obsolete_after_publish(site, reserved, hide):
    db, manifest = reserved
    site.call("POST", "uploads/item/commit")
    if hide:
        site.call("PUT", "versions/item/protection?enabled=false")
        site.call("DELETE", "versions/item")
        age(site, "item")
    # Even a still-active upload grant cannot make the stale intent valid again.
    assert retention.sweep(site.registry)
    assert not db.execute("SELECT 1 FROM collection WHERE project=%s", (site.project,)).fetchone()
    row = db.execute(
        "SELECT state,staging_cleared FROM versions WHERE project=%s", (site.project,)
    ).fetchone()
    assert row == {"state": "hidden" if hide else "ready", "staging_cleared": False}
    key = object_key(site.project, "item", manifest.digest(), 0)
    assert site.objects.read(key, manifest.members[0])
    site.call("PUT", "versions/item/collection?discard=true", code=409)


def test_discard_survives_a_lost_delete_response(site, reserved, monkeypatch):
    db, _ = reserved
    site.call("PUT", "versions/item/collection?discard=false", code=409)
    age(site, "item")
    original = site.objects.signer.delete_object

    def lost(**kwargs):
        original(**kwargs)
        raise EndpointConnectionError(endpoint_url="lost response")

    with monkeypatch.context() as patch:
        patch.setattr(site.objects.signer, "delete_object", lost)
        assert retention.sweep(site.registry)

    def state():
        return db.execute("SELECT state FROM versions WHERE project=%s", (site.project,)).fetchone()

    assert state() == {"state": "discarding"}
    site.call("PUT", "versions/item/collection?discard=false", code=409)
    row = db.execute(
        "UPDATE collection SET due=now() WHERE project=%s RETURNING discard,reason", (site.project,)
    ).fetchone()
    assert row == {"discard": True, "reason": "EndpointConnectionError"}
    assert retention.sweep(site.registry)
    assert state() == {"state": "discarded"}
