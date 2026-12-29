"""Application and storage operations share a transactional gate and drain collectors."""

from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from tools.delivery import admission
from workbench.access import Conflict, writable
from workbench.execution import gates
from workbench.storage import database
from workbench.storage.capacity import digest


@pytest.fixture
def empty(services):
    # Each test needs an independent queue, grants and migration history.
    source, _ = services
    name = "delivery_" + uuid4().hex
    with source.session() as session:
        session.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
    return database.Database(make_conninfo(source.dsn, options="-csearch_path=" + name))


@pytest.fixture
def target():
    return dict(
        namespace="lab", runtime={}, schema=admission.migrations(Path(database.__file__).parent)
    )


def test_migrate_closed_and_fail_without_mutating_an_open_database(empty, target):
    with empty.session() as db:
        assert admission.close(db, first=True, seconds=0) == "empty"
        with pytest.raises(Conflict):
            admission.close(db, first=False, seconds=0)
    with pytest.raises(ValueError):
        admission.migrate(empty, dict(target, schema=["unexpected"]))
    assert admission.migrate(empty, target) == target["schema"]
    with empty.session() as db:
        with pytest.raises(Conflict):
            writable(db)
        admission.activate(db, None, target, None)
        writable(db)
    with pytest.raises(RuntimeError, match="close"):
        admission.migrate(empty, target)
    with empty.session() as db:
        writable(db)
        admission.close(db, first=False, seconds=0)
        db.execute("UPDATE schema_version SET checksum='mismatch' WHERE version=1")
    with pytest.raises(RuntimeError, match="schema"):
        admission.migrate(empty, target)
    with empty.session() as db:
        with pytest.raises(Conflict):
            admission.activate(db, None, target, None)
        with pytest.raises(Conflict):
            writable(db)


def test_live_collectors_and_late_grants_keep_an_application_in_drain(empty, target):
    admission.migrate(empty, target)
    with empty.session() as db, empty.session() as writer:
        admission.activate(db, None, target, None)
        writer.execute("SELECT pg_advisory_lock_shared(581672)")
        with pytest.raises(Conflict, match="collection"):
            admission.close(db, first=False, seconds=0)
        writer.execute("SELECT pg_advisory_unlock_shared(581672)")
        with pytest.raises(Conflict):
            writable(db)
        writable(db, finishing=True)
        writer.execute("""INSERT INTO versions
            (project,id,owner_id,kind,sha256,manifest,state,registered_at,expires_at,grant_until)
            VALUES ('d','v','u','weights','digest','{}','ready',now(),now(),now()+interval '1 hour')""")
        with pytest.raises(Conflict, match="grants"):
            gates.maintenance(db, "closed")
        writer.execute("UPDATE versions SET state='deleting',grant_until=now()-interval '1 second'")
        with pytest.raises(Conflict, match="waiting"):
            gates.maintenance(db, "closed")
        writer.execute("UPDATE versions SET state='released'")
        gates.maintenance(db, "closed")
        with pytest.raises(Conflict):
            writable(db, finishing=True)


def test_binding_activation_rollback_and_held_work_remain_independent(
    empty, enabled, target, tmp_path
):
    admission.migrate(empty, target)
    trial = enabled.model_copy(update={"packaged": True})
    target["runtime"] = {"template": trial.digest()}
    images = admission.roles(trial)
    with pytest.raises(ValueError):
        admission.binding(tmp_path, target, images)
    (tmp_path / (trial.digest() + ".json")).write_bytes(trial.canonical_bytes())
    with pytest.raises(ValueError, match="differs"):
        admission.binding(tmp_path, target, {})
    assert trial == admission.binding(tmp_path, target, images)
    with empty.session() as db:
        admission.activate(db, trial, target, None)
        prior = dict(images=images, runtime=target["runtime"])
        project = trial.inputs.project
        db.execute(
            """INSERT INTO runs(project,id,request_key,created_by,request,config_sha256,state)
             VALUES (%s,'held','k','alice','{}',%s,'preparing')""",
            (project, digest({})),
        )
        db.execute(
            """INSERT INTO dispatch(project,run_id,site,gpu,interactive,paused)
                VALUES(%s,'held',%s,true,false,true)""",
            (project, trial.model_dump_json()),
        )
        admission.close(db, first=False, seconds=0)
        assert admission.activate(db, trial, target, prior, rollback=True) == "compatible"
        newer = trial.model_copy(update={"minimum_mib": trial.minimum_mib + 1})
        updated = dict(target, runtime={"template": newer.digest()})
        with pytest.raises(Conflict, match="drift"):
            admission.activate(db, newer, updated, dict(runtime={"template": "0" * 64}))
        admission.activate(db, newer, updated, prior)
        assert admission.references(db) == [images]
        assert db.execute("SELECT paused FROM dispatch").fetchone()["paused"]
        assert (
            db.execute("SELECT template FROM active_bindings").fetchone()["template"]
            == newer.digest()
        )
        db.execute("UPDATE runs SET state='cancelled'")
        assert admission.references(db) == []


def test_application_maintenance_cannot_release_someone_elses_hold(empty, target):
    with empty.session() as db:
        assert admission.close(db, first=True, seconds=0, operation="first") == "empty"
        assert admission.abandon(db, "first") == "empty"
        admission.migrate(empty, target, operation="first")
        with pytest.raises(psycopg.Error, match="verification"):
            gates.maintenance(db, "open")
        with pytest.raises(Conflict, match="ownership"):
            admission.abandon(db, "unrelated")
        assert admission.abandon(db, "first") == "closed"
        with pytest.raises(Conflict):
            writable(db)
        assert admission.close(db, first=True, seconds=0, operation="reinstall") == "closed"
        admission.migrate(empty, target, operation="reinstall")
        with pytest.raises(Conflict, match="ownership"):
            admission.activate(db, None, target, None, operation="unrelated")
        admission.activate(db, None, target, None, operation="reinstall")
        writable(db)
        assert admission.activate(db, None, target, None, operation="reinstall") == "open"
        assert admission.close(db, first=False, seconds=0, operation="upgrade") == "closed"
        with pytest.raises(Conflict, match="ownership"):
            admission.migrate(empty, target, operation="unrelated")
        admission.migrate(empty, target, operation="upgrade")
        admission.activate(db, None, target, dict(runtime={}), operation="upgrade")
        writable(db)
