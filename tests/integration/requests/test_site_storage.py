"""Attended-stop decisions use a real isolated PostgreSQL and S3 sample, no service signals."""

import json
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from contracts.api import External, Manifest, Upload
from contracts.artifacts import Member
from tools.delivery import storage
from tools.delivery.records import Records
from workbench.access import Conflict, User
from workbench.execution import gates
from workbench.resources import assets
from workbench.resources.versions import Registry
from workbench.storage.capacity import digest, identity, load
from workbench.storage.content import Entry, Mismatch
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


@pytest.mark.parametrize("fault", [dict(replayed=1), dict(forced=True)])
def test_same_instance_fault_survives_clean_replacement(station, fault):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report.update(fault)
    with pytest.raises(Conflict, match="distinct"):
        command.execute("reopen", "planned", attended=True)
    pending = load(command.store.pointer)["pending"]
    assert pending["phase"] == "recovery"
    report.update(instance="next", replayed=0, forced=False)
    with pytest.raises(Conflict, match="review"):
        command.execute("reopen", "planned", attended=True)
    assert load(command.store.pointer)["pending"]["shutdown"] == pending["shutdown"]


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


def protected_sample(command, reader):
    project = command.site
    with command.database.session() as db:
        db.execute("INSERT INTO project_members VALUES (%s,'operator','owner')", (project,))
    registry = Registry(command.database, {}, reader)
    ref = registry.inspect(project, User("operator"), "sample").version
    return registry, ref


@pytest.mark.parametrize("verify", [False, True])
def test_slow_storage_read_prevents_close_until_its_session_exits(station, verify):
    command, _ = station

    class InFlight:
        def read(self, *args):
            command.execute("drain", "ongoing")
            with pytest.raises(Conflict, match="read"):
                command.execute("close", "ongoing")
            assert command.execute("defer", "ongoing") == "open"
            return command.reader.read(*args)

    registry, ref = protected_sample(command, InFlight())

    def identify():
        return User("operator")

    if verify:
        assert assets.check(registry, command.site, identify, "sample", ref.sha256)["valid"]
    else:
        out = BytesIO()
        registry.read(command.site, identify, ref, 0, out)
        assert out.read() == b"independent protected object"
    handoff(command)


def test_storage_handoff_blocks_downloads_but_preserves_history(station):
    command, report = station
    registry, ref = protected_sample(command, command.reader)

    def identify():
        return User("operator")

    with command.database.session() as db:
        gates.maintenance(db, "draining")
        gates.maintenance(db, "closed")
        registry.read(command.site, identify, ref, 0, BytesIO())
        gates.maintenance(db, "open")
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    with pytest.raises(Conflict, match="storage"):
        registry.read(command.site, identify, ref, 0, BytesIO())
    assert registry.inspect(command.site, identify(), "sample").available
    report["instance"] = "next"
    assert command.execute("reopen", "planned", attended=True) == "open"
    registry.read(command.site, identify, ref, 0, BytesIO())


def test_storage_hold_keeps_the_current_binding(station, enabled):
    command, _ = station
    replacement = enabled.model_copy(update={"root": "/replacement"})
    with command.database.session() as db:
        gates.activate(db, enabled)
        handoff(command)
        with pytest.raises(Conflict, match="maintenance"):
            gates.activate(db, replacement, enabled.digest())
        assert command.execute("defer", "planned") == "open"
        assert gates.activate(db, replacement, enabled.digest()) == replacement.digest()


@pytest.mark.parametrize("changed", ["owner", "volume"])
def test_handoff_rechecks_ownership_after_external_observation(station, changed):
    command, _ = station
    handoff(command)
    observer = command.check

    def change(*args, **kwargs):
        if changed == "owner":
            with command.database.session() as db:
                db.execute("UPDATE recovery_state SET hold='storage:different'")
        else:
            volume = command.store.root.parent / "volume"
            volume.rename(volume.with_name("original-volume"))
            volume.mkdir()
        return observer(*args, **kwargs)

    command.check = change
    with pytest.raises(Conflict, match=changed):
        command.execute("handoff", "planned", attended=True)
    assert load(command.store.pointer)["pending"]["phase"] == "closed"


def reviewed_recovery(command, report, monkeypatch):
    receipt = command.store.root / "review.json"
    checked = dict(schema="storage-review/1", consistent=True, boundary=digest("reviewed"))
    receipt.write_text(json.dumps(checked))
    monkeypatch.setattr(storage, "review", lambda *args: checked)
    report.update(
        review=sha256(receipt.read_bytes()).hexdigest(),
        references_reconciled=True,
        logs_reconciled=True,
        authority_reconciled=True,
    )
    return receipt


@pytest.mark.parametrize("missing", ["review", "references_reconciled", "ready"])
def test_failed_recover_cannot_erase_a_replay(station, monkeypatch, missing):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report.update(instance="replacement", replayed=131)
    receipt = reviewed_recovery(command, report, monkeypatch)
    value = report.pop(missing)
    with pytest.raises(Conflict):
        command.execute("recover", "planned", attended=True, audit=receipt)
    fault = load(command.store.pointer)["pending"]
    assert fault["phase"] == "recovery"
    report[missing] = value
    report["replayed"] = 0
    with pytest.raises(Conflict, match="review"):
        command.execute("reopen", "planned", attended=True)
    assert load(command.store.pointer)["pending"]["shutdown"] == fault["shutdown"]
    assert command.execute("recover", "planned", attended=True, audit=receipt) == "open"


def interrupt_opening(command, monkeypatch, action):
    step = command.step

    def interrupt(phase, **fields):
        step(phase, **fields)
        if phase == "opening":
            raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(command, "step", interrupt)
        with pytest.raises(InterruptedError):
            command.execute(action, "planned", attended=True)
    journal = load(command.store.pointer)["pending"]
    assert journal["phase"] == "opening" and journal["decision"] == action
    return journal


@pytest.mark.parametrize(
    "changed",
    [
        dict(replayed=1),
        dict(instance="different"),
        dict(instance="original"),
        dict(ready=False, replayed=1),
        dict(passed=False, replayed=1),
    ],
)
def test_reopen_interruption_before_commit_requires_review_on_new_fault(
    station, monkeypatch, changed
):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report["instance"] = "next"
    interrupt_opening(command, monkeypatch, "reopen")
    with command.database.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
    report.update(changed)
    with pytest.raises(Conflict, match="review"):
        command.execute("reopen", "planned", attended=True)
    fault = load(command.store.pointer)["pending"]
    assert fault["phase"] == "recovery"
    report.update(replayed=0, instance="next", ready=True, passed=True)
    with pytest.raises(Conflict, match="review"):
        command.execute("reopen", "planned", attended=True)
    assert load(command.store.pointer)["pending"]["shutdown"] == fault["shutdown"]
    receipt = reviewed_recovery(command, report, monkeypatch)
    assert command.execute("recover", "planned", attended=True, audit=receipt) == "open"


def test_repeat_external_registration_in_flight_blocks_storage_close(
    station, tmp_path, monkeypatch
):
    command, _ = station
    registry, _ = protected_sample(command, command.reader)
    project = command.site
    path = tmp_path / "model.bin"
    path.write_bytes(b"weights")
    manifest = Manifest(members=(Member.measure(tmp_path, path.name),))
    entry = Entry(tmp_path, Upload(kind="weights", manifest=manifest))
    registry.catalog[project, "lib", "model"] = entry
    ref = External(library="lib", entry="model", sha256=manifest.version("weights").sha256)

    def identify():
        return User("operator")

    registry.register(project, identify, "weights", ref)
    original = Entry.check

    def slow_check(self, expected):
        command.execute("drain", "pending")
        with pytest.raises(Conflict, match="read"):
            command.execute("close", "pending")
        original(self, expected)

    path.write_bytes(b"changed")
    monkeypatch.setattr(Entry, "check", slow_check)
    with pytest.raises(Mismatch):
        registry.register(project, identify, "weights", ref)
    assert not registry.inspect(project, identify(), "weights").available
    assert command.execute("close", "pending") == "closed"


def test_transient_unready_after_interrupted_reopen_can_retry(station, monkeypatch):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report["instance"] = "next"
    prior = interrupt_opening(command, monkeypatch, "reopen")
    del report["replayed"]
    report["ready"] = False
    with pytest.raises(Conflict, match="ready"):
        command.execute("reopen", "planned", attended=True)
    assert load(command.store.pointer)["pending"] == prior
    report.update(ready=True, replayed=0)
    assert command.execute("reopen", "planned", attended=True) == "open"


def test_readback_cannot_reopen_a_different_volume(station):
    command, report = station
    handoff(command)
    command.execute("handoff", "planned", attended=True)
    report["instance"] = "next"
    reader = command.reader

    class ChangedVolume:
        def read(self, *args):
            result = reader.read(*args)
            volume = command.store.root.parent / "volume"
            volume.rename(volume.with_name("sample-volume"))
            volume.mkdir()
            return result

    command.reader = ChangedVolume()
    with pytest.raises(Conflict, match="volume"):
        command.execute("reopen", "planned", attended=True)
    with command.database.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        assert db.execute("SELECT hold FROM recovery_state").fetchone()["hold"] == "storage:planned"


def test_interrupted_defer_can_finish_drain_after_service_loss(station, monkeypatch):
    command, report = station
    assert command.execute("drain", "planned") == "draining"
    prior = interrupt_opening(command, monkeypatch, "defer")
    report["instance"] = "replacement"
    with pytest.raises(Conflict, match="changed"):
        command.execute("defer", "planned")
    with pytest.raises(Conflict, match="another"):
        command.execute("close", "foreign")
    assert command.execute("close", "planned") == "closed"
    with pytest.raises(Conflict):
        command.execute("handoff", "planned", attended=True)
    receipt = reviewed_recovery(command, report, monkeypatch)
    assert command.execute("recover", "planned", attended=True, audit=receipt) == "open"
    completed = load(command.store.pointer)["last_storage"]
    assert completed["decision"] == "recover"
    assert completed["interrupted"] == [{k: prior[k] for k in ("decision", "observed", "evidence")}]
