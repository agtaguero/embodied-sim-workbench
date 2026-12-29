"""Attended-stop decisions use a real isolated PostgreSQL and S3 sample, no service signals."""

import json
from hashlib import sha256
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from contracts.api import Manifest
from contracts.artifacts import Member
from tools.delivery import storage
from tools.delivery.records import Records
from workbench.access import Conflict
from workbench.execution import gates
from workbench.storage.capacity import digest, identity, load
from workbench.storage.content import Mismatch
from workbench.storage.database import Database
from workbench.storage.objects import Objects, object_key


@pytest.fixture
def station(services, tmp_path):
    source, clients = services
    project = "storage_" + uuid4().hex
    with source.session() as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(project)))
    database = Database(make_conninfo(source.dsn, options="-csearch_path=" + project))
    database.initialize()
    data = b"independent protected object"
    member = Member(path="sample.dat", size=len(data), sha256=sha256(data).hexdigest())
    manifest = Manifest(members=(member,))
    key = object_key(project, "sample", manifest.digest(), 0)
    clients["publisher"].put_object(Bucket="final", Key=key, Body=data, IfNoneMatch="*")
    with database.session() as db:
        db.execute(
            """INSERT INTO versions
        (project,id,owner_id,kind,sha256,manifest,state,registered_at,expires_at,protected)
        VALUES (%s,'sample','operator','weights',%s,%s,'ready',now(),now(),true)""",
            (project, member.sha256, manifest.model_dump_json()),
        )
    volume = tmp_path / "volume"
    volume.mkdir()
    store = Records(tmp_path / "records")
    store.initialize()
    policy = dict(
        site=project,
        records=str(store.root),
        storage=dict(
            instance="original",
            service=digest("4.59"),
            sample=dict(project=project, version="sample", manifest=manifest.digest(), index=0),
            volume=dict(path=str(volume), identity=identity(volume)),
            observe=["observer"],
        ),
    )
    report = dict(
        passed=True,
        evidence="isolated status fixture",
        instance="original",
        single_instance=True,
        ready=True,
        writable_volume=True,
        requests_idle=True,
        multipart_idle=True,
        metadata_durable=True,
        old_stopped=True,
        bindings_valid=True,
        isolated_write=True,
        denial=True,
        signal="SIGTERM",
        elapsed_ms=29010,
        exit_code=0,
        components_closed=True,
        replayed=0,
        forced=False,
        oom=False,
    )

    def check(argv, images, target, *, context):
        assert argv == ["observer"]
        return dict(report, target=target, context=context)

    reader = Objects(None, clients["publisher"], None, "final")
    command = storage.Maintenance(policy, database, reader, check)
    return command, report


def test_only_the_drain_owner_can_defer_while_the_original_service_is_healthy(station):
    command, report = station
    marker = command.store.root / "recovery.json"
    marker.touch()
    with pytest.raises(RuntimeError, match="recovery"):
        command.execute("drain", "first")
    marker.unlink()
    assert command.execute("drain", "first") == "draining"
    with command.database.session() as db:
        with pytest.raises(psycopg.Error, match="verification"):
            gates.maintenance(db, "open")
        db.execute("UPDATE versions SET grant_until=now()+interval '1 hour'")
        with pytest.raises(Conflict, match="grants"):
            command.execute("close", "first")
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "draining"
        with pytest.raises(Conflict, match="another"):
            command.execute("defer", "foreign")
        report["ready"] = False
        with pytest.raises(Conflict, match="ready"):
            command.execute("defer", "first")
        report.update(ready=True, instance="unexpected")
        with pytest.raises(Conflict, match="changed"):
            command.execute("defer", "first")
        report["instance"] = "original"
        assert command.execute("defer", "first") == "open"
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "open"
        with pytest.raises(Conflict):
            command.execute("drain", "first")


def handoff(command):
    command.execute("drain", "planned")
    command.execute("close", "planned")
    # An older CLI cannot bypass a storage fence, even while the owner is offline.
    with command.database.session() as db, pytest.raises(psycopg.Error, match="verification"):
        gates.maintenance(db, "open")


def test_handoff_requires_flush_and_post_restart_readback(station):
    command, report = station
    handoff(command)
    with pytest.raises(ValueError, match="attended"):
        command.execute("handoff", "planned")
    report["metadata_durable"] = False
    with pytest.raises(Conflict, match="metadata"):
        command.execute("handoff", "planned", attended=True)
    report["metadata_durable"] = True
    assert command.execute("handoff", "planned", attended=True) == "attended-handoff"
    with pytest.raises(Conflict):
        command.execute("defer", "planned")
    with pytest.raises(Conflict, match="distinct"):
        command.execute("reopen", "planned", attended=True)
    report["instance"] = "next"
    for key in ("ready", "writable_volume", "old_stopped", "denial", "multipart_idle"):
        report[key] = False
        with pytest.raises(Conflict, match=key):
            command.execute("reopen", "planned", attended=True)
        report[key] = True
    with command.database.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
    assert command.execute("reopen", "planned", attended=True) == "open"
    state = load(command.store.pointer)
    assert not state["pending"]
    assert state["last_storage"]["sample"]["size"] == len(b"independent protected object")


def test_replay_or_incomplete_shutdown_requires_independent_audit(station, tmp_path, monkeypatch):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report.update(instance="restarted", replayed=131)
    with pytest.raises(Conflict, match="abnormal"):
        command.execute("reopen", "planned", attended=True)
    report["replayed"] = 0
    with pytest.raises(Conflict, match="abnormal"):
        command.execute("reopen", "planned", attended=True)
    receipt = tmp_path / "review.json"
    checked = dict(schema="storage-review/1", consistent=True, boundary=digest("reviewed"))
    receipt.write_text(json.dumps(checked))
    monkeypatch.setattr(storage, "review", lambda *args: checked)
    with pytest.raises(Conflict, match="review"):
        command.execute("recover", "planned", attended=True, audit=receipt)
    report.update(
        review=sha256(receipt.read_bytes()).hexdigest(),
        logs_reconciled=True,
        authority_reconciled=True,
    )
    with pytest.raises(Conflict, match="references_reconciled"):
        command.execute("recover", "planned", attended=True, audit=receipt)
    report["references_reconciled"] = True
    checked["consistent"] = False
    with pytest.raises(Conflict, match="boundary"):
        command.execute("recover", "planned", attended=True, audit=receipt)
    checked["consistent"] = True
    assert command.execute("recover", "planned", attended=True, audit=receipt) == "open"


def test_unreadable_s3_sample_and_interrupted_reopen_keep_the_journal(station, monkeypatch):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report["instance"] = "restarted"
    real = command.reader

    class Unavailable:
        def read(self, key, member):
            raise Mismatch

    command.reader = Unavailable()
    with pytest.raises(Mismatch):
        command.execute("reopen", "planned", attended=True)
    command.reader = real
    save = storage.save

    def interrupt(path, state):
        if path == command.store.pointer and not state["pending"]:
            raise InterruptedError
        save(path, state)

    monkeypatch.setattr(storage, "save", interrupt)
    with pytest.raises(InterruptedError):
        command.execute("reopen", "planned", attended=True)
    monkeypatch.setattr(storage, "save", save)
    assert load(command.store.pointer)["pending"]["phase"] == "opening"
    report["instance"] = "different"
    with pytest.raises(Conflict, match="prior"):
        command.execute("reopen", "planned", attended=True)
    report["instance"] = "restarted"
    assert command.execute("reopen", "planned", attended=True) == "open"
