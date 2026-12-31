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


def install_prior(db, target, count):
    db.execute("CREATE TABLE schema_version (version integer PRIMARY KEY, checksum text NOT NULL)")
    for version, checksum in enumerate(target["schema"][:count], 1):
        path = Path(database.__file__).with_name(f"{version:03d}.sql")
        db.execute(path.read_text())
        db.execute("INSERT INTO schema_version VALUES (%s,%s)", (version, checksum))


@pytest.mark.parametrize("count", [3, 4, 5])
def test_close_and_migrate_before_recovery_fence(empty, target, count):
    with empty.session() as db:
        install_prior(db, target, count)
        assert admission.close(db, first=False, seconds=0, operation="upgrade") == "closed"
    assert admission.migrate(empty, target, operation="upgrade") == target["schema"]
    with empty.session() as db:
        assert (
            db.execute("SELECT hold FROM recovery_state").fetchone()["hold"]
            == "application:upgrade"
        )
        assert admission.activate(db, None, target, None, operation="upgrade") == "open"
        writable(db)


@pytest.mark.parametrize("count", [5, 6, 9])
def test_missing_recovery_fence_requires_verified_prior_schema(empty, target, count):
    with empty.session() as db:
        install_prior(db, target, count)
        if count == 5:
            db.execute("UPDATE schema_version SET checksum='wrong' WHERE version=2")
        else:
            db.execute("ALTER TABLE recovery_state RENAME TO unavailable_recovery_state")
        with pytest.raises(Conflict, match="fence"):
            admission.ownership(db, "upgrade", claim=True)
        with pytest.raises(Conflict, match="fence"):
            admission.close(db, first=False, seconds=0, operation="upgrade")
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "open"


@pytest.mark.parametrize("count", [0, 3, 4, 5])
def test_migration_and_first_claim_are_atomic(empty, target, count, monkeypatch):
    with empty.session() as db:
        if count:
            install_prior(db, target, count)
        admission.close(db, first=not count, seconds=0, operation="original")
    original = admission.ownership

    def interrupt(db, operation, **options):
        if options.get("claim"):
            assert admission.schema(db) == target["schema"]
            raise InterruptedError("after schema, before first claim")
        return original(db, operation, **options)

    with monkeypatch.context() as temporary:
        temporary.setattr(admission, "ownership", interrupt)
        with pytest.raises(InterruptedError, match="before first claim"):
            admission.migrate(empty, target, operation="original")
    with empty.session() as db:
        if count:
            assert admission.schema(db) == target["schema"][:count]
        else:
            assert not admission.installed(db)
    for _ in range(2):
        assert admission.migrate(empty, target, operation="original") == target["schema"]
    with empty.session() as db:
        assert db.execute("SELECT hold FROM recovery_state").fetchone()["hold"] == (
            "application:original"
        )
    with pytest.raises(Conflict, match="ownership"):
        admission.migrate(empty, target, operation="unrelated")


def test_closed_fenced_station_cannot_be_claimed_by_migrate(empty, target):
    with empty.session() as db:
        install_prior(db, target, 6)
        db.execute("UPDATE admission SET mode='closed'")
    with pytest.raises(Conflict, match="ownership"):
        admission.migrate(empty, target, operation="unrelated")
    with empty.session() as db:
        assert admission.schema(db) == target["schema"][:6]
        assert db.execute("SELECT hold FROM recovery_state").fetchone()["hold"] is None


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
        writer.execute("""UPDATE versions SET state='deleting',removal_epoch=protection_epoch,
            grant_until=now()-interval '1 second'""")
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


def test_upgrade_collection_from_009(empty, target, site):
    from workbench.execution import retention
    from workbench.resources.versions import Registry
    from workbench.storage.objects import object_key

    from .test_versions import upload

    data = b"legacy bytes"
    manifest = upload(data).manifest
    key = object_key(site.project, "legacy", manifest.digest(), 0)
    site.objects.publisher.put_object(Bucket="final", Key=key, Body=data, IfNoneMatch="*")
    owner = site.tokens["owner"]
    sha = manifest.version("legacy").sha256
    with empty.session() as db:
        install_prior(db, target, 9)
        db.execute(
            "INSERT INTO project_members VALUES (%s,%s,'owner')", (site.project, owner.subject)
        )
        db.execute(
            """INSERT INTO versions
            (project,id,owner_id,kind,sha256,manifest,state,registered_at,expires_at)
            VALUES (%s,'legacy',%s,'material',%s,%s,'hidden',now(),now())""",
            (site.project, owner.subject, sha, manifest.model_dump_json()),
        )
        db.execute(
            """INSERT INTO collection(project,version_id,requested_by,discard)
                VALUES (%s,'legacy',%s,false)""",
            (site.project, owner.subject),
        )
        assert admission.close(db, first=False, seconds=0, operation="upgrade") == "closed"
    assert admission.migrate(empty, target, operation="upgrade") == target["schema"]
    registry = Registry(empty, {}, site.objects)
    with empty.session() as db:
        # The old worker would infer final removal from visibility alone.
        # Its statement must fail before any S3 request, even on rollback.
        with pytest.raises(psycopg.errors.CheckViolation, match="removal_epoch"):
            db.execute("UPDATE versions SET state='deleting' WHERE id='legacy'")
        with pytest.raises(psycopg.errors.CheckViolation, match="removal_epoch"):
            db.execute("""UPDATE versions SET state='deleting',removal_epoch=protection_epoch+1
                WHERE id='legacy'""")
        prior = dict(target, schema=target["schema"][:9])
        for rollback in (True, False):
            with pytest.raises(Conflict, match="collection"):
                admission.activate(db, None, prior, prior, rollback=rollback, operation="upgrade")
            assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        assert admission.activate(db, None, target, None, operation="upgrade") == "open"
        assert retention.sweep(registry)
        assert registry.inspect(site.project, owner, "legacy").state == "hidden"
        assert site.objects.read(key, manifest.members[0])
        assert not db.execute("SELECT 1 FROM collection").fetchone()
        retention.schedule(db, site.project, owner, "legacy", release=sha)
        assert db.execute("SELECT release_epoch FROM collection").fetchone()["release_epoch"] == 0
        assert retention.sweep(registry)
        assert registry.inspect(site.project, owner, "legacy").state == "released"
        assert not site.objects.read(key, manifest.members[0])
