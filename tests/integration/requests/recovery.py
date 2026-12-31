"""Explicit destructive-fault exercise for tools/recovery/rehearse.sh's disposable services."""

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from psycopg import sql

from apps.api import create_app
from apps.api.trial import make_registry
from apps.orchestrator.trial import bind
from contracts.api import External, Manifest, Run, Upload
from contracts.api.trial import Trial
from contracts.artifacts import Member
from contracts.execution import Binding
from tools.delivery.records import Records
from tools.recovery import acceptance, backup, media, sources
from tools.recovery.media import Vault
from tools.recovery.reconcile import addition, reconcile
from tools.recovery.restore import Recovery
from workbench.access import Conflict, Pod, User
from workbench.execution import queue
from workbench.execution.retention import collect
from workbench.execution.runs import inputs as run_inputs
from workbench.resources.protection import summary
from workbench.resources.versions import Registry
from workbench.storage.capacity import Capacity, Full, encode, identity, load, save
from workbench.storage.content import Entry, Mismatch
from workbench.storage.database import Database
from workbench.storage.objects import Objects, object_key

from .conftest import Site
from .test_datasets import finish
from .test_runs import prepare
from .test_scheduler import free, registered
from .test_versions import upload

pytest_plugins = [__package__ + ".test_datasets"]


@pytest.fixture(scope="session", autouse=True)
def online():
    from botocore.exceptions import BotoCoreError, ClientError
    from psycopg import OperationalError

    if os.environ.get("WB_RECOVERY_LAB") != "1":
        pytest.fail("use only the disposable recovery harness")
    for suffix in ("", "2"):
        password = Path("/fixtures/password" + suffix).read_text().strip()
        db = Database(
            f"host=db{suffix} user=postgres password={password} dbname=postgres connect_timeout=2"
        )
        s3 = sources.objects(
            dict(
                endpoint=f"http://sea{suffix}:8333",
                credentials=f"/fixtures/bootstrap{suffix}.json",
                stage="stage",
                final="final",
            )
        )
        for retry in range(60):
            try:
                with db.session() as connection:
                    assert connection.info.server_version == 160016
                s3.publisher.list_buckets()
                break
            except (OperationalError, BotoCoreError, ClientError):
                if retry == 59:
                    raise
                time.sleep(0.5)


def folder(path):
    path.mkdir(mode=0o700)
    return path


def side(key, suffix, nvme, hdd):
    password = Path("/fixtures/password" + suffix).read_text().strip()
    url = f"host=db{suffix} user=postgres password={password} dbname="
    with Database(url + "postgres").session() as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(key)))
        for role in ("recovery_reader", "recovery_user"):
            if not db.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,)).fetchone():
                db.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        db.execute("GRANT recovery_reader TO recovery_user")
    root = folder(nvme / ("site" + suffix))
    volumes = {}
    for label, path in (("nvme", nvme), ("hdd", hdd)):
        dest = folder(path / ("archive" + suffix))
        volumes[label] = dict(
            path=str(dest), identity=identity(dest), reserve=1 << 30, eviction=0, runtime=0
        )
    state = folder(root / "state")
    Capacity(state, volumes).initialize()
    records = root / "records"
    Records(records).initialize()
    peak = dict(nvme=512 << 20, hdd=512 << 20)
    config = dict(
        site=key,
        records=str(records),
        max_age_seconds=1,
        capacity=dict(root=str(state), volumes=volumes, snapshot=peak.copy(), restore=peak.copy()),
        s3=dict(
            endpoint=f"http://sea{suffix}:8333",
            credentials=f"/fixtures/bootstrap{suffix}.json",
            stage="stage-" + key,
            final="final-" + key,
        ),
    )
    objects = sources.objects(config["s3"])
    for bucket in (objects.stage, objects.final):
        objects.publisher.create_bucket(Bucket=bucket)
    return config, Database(url + key)


@dataclass
class Pair:
    source: dict
    db: Database
    target: dict
    other: Database
    nvme: Path
    hdd: Path

    def configure(self, site, trial=None):
        rows = {
            name: dict(
                project=p, library=lib, root=str(e.root), asset=e.asset.model_dump(mode="json")
            )
            for (p, lib, name), e in site.registry.catalog.items()
        }
        path = self.nvme / "catalog.json"
        path.write_text(json.dumps(rows))
        self.source["catalog"] = str(path)
        if trial:
            bundle = folder(self.hdd / "inputs")
            (bundle / "data").write_bytes(b"a")
            self.source["inputs"] = str(bundle)
            self.source["trial"] = str(self.nvme / "trial.json")
            Path(self.source["trial"]).write_bytes(trial.canonical_bytes())

            def moved(bundle):
                images = {
                    role: image.replace("local/", "restored/")
                    for role, image in bundle.images.items()
                }
                return bundle.model_copy(
                    update=dict(namespace="new", node="recovered", images=images)
                )

            other = trial.model_copy(
                update=dict(
                    control_url="https://isolated",
                    root="/another",
                    inputs=moved(trial.inputs),
                    production=tuple(
                        p.model_copy(update=dict(inputs=moved(p.inputs))) for p in trial.production
                    ),
                    evaluations=tuple(
                        p.model_copy(update=dict(inputs=moved(p.inputs))) for p in trial.evaluations
                    ),
                )
            )
            self.target["trial"] = str(self.nvme / "target.json")
            Path(self.target["trial"]).write_bytes(other.canonical_bytes())

    def capture(self, point, scope="data"):
        backup.snapshot(self.source, point, scope)
        return backup.copy(self.source, point)["sha256"]

    def recover(self, point, expected, monkeypatch, *, survivor=None):
        monkeypatch.setenv("PG_DSN", self.other.dsn)
        target = Recovery(self.target, point, expected, survivor=survivor)
        start = time.perf_counter()
        receipt = target.restore()
        elapsed = time.perf_counter() - start
        print(
            json.dumps(
                dict(
                    point=point,
                    scope=receipt["scope"],
                    objects=receipt["objects"],
                    versions=receipt["covered"],
                    seconds=round(elapsed, 3),
                    transfer=receipt["transfer"],
                    tx=receipt["boundary"]["transactions"],
                )
            )
        )
        assert receipt["target"] == "closed" and not receipt["write_authority"]
        return target

    def registry(self):
        # Use the API/collector composition. Only credentials and the endpoint
        # are provided by the new site, never the expected buckets or prefix.
        settings = self.target["s3"]
        credentials = json.loads(Path(settings["credentials"]).read_bytes())
        with patch.dict(os.environ, OBJECT_ENDPOINT=settings["endpoint"]):
            result = make_registry(
                self.other,
                dict(uploader=credentials, publisher=credentials),
                directory=Path(self.target["output"]),
            )
        assert (result.objects.stage, result.objects.final, result.objects.prefix) == (
            settings["stage"],
            settings["final"],
            settings["prefix"],
        )
        return result


def store(config):
    raw = sources.objects(config["s3"])
    return Objects(raw.publisher, raw.publisher, raw.stage, raw.final, raw.prefix)


@pytest.fixture
def pair(monkeypatch):
    key = "wb" + uuid4().hex[:12]
    nvme = folder(Path("/nvme") / key)
    hdd = folder(Path("/hdd") / key)
    source, db = side(key, "", nvme, hdd)
    target, other = side(key + "t", "2", nvme, hdd)
    target.update(
        archive=source["capacity"]["volumes"],
        output=str(folder(nvme / "output")),
        isolated=True,
        approver="alice",
    )
    target["s3"]["prefix"] = "restored"
    db.initialize()
    monkeypatch.setenv("PG_DSN", db.dsn)
    with db.session() as conn:
        conn.execute("GRANT SELECT ON versions TO recovery_reader")
    return Pair(source, db, target, other, nvme, hdd)


@pytest.fixture
def site(pair):
    project = "lab"
    users = dict(
        owner=User("alice"), reader=User("bob"), editor=User("carol"), worker=Pod(uuid4().hex)
    )
    with pair.db.session() as db:
        for role in ("owner", "reader", "editor"):
            db.execute(
                "INSERT INTO project_members VALUES (%s,%s,%s)",
                (project, users[role].subject, role),
            )
    registry = Registry(pair.db, {}, store(pair.source))
    with TestClient(create_app(registry, users.get)) as api:
        yield Site(api, registry, project, users)


def send(site, key, data, *, protect=True):
    ref = site.call("PUT", "uploads/" + key, upload(data))
    site.stage(key, data)
    site.call("POST", "uploads/" + key + "/commit")
    if not protect:
        site.call("PUT", f"versions/{key}/protection?enabled=false")
    return ref


def states(site):
    with site.db.session() as db:
        return {row["version_id"]: row["state"] for row in summary(db, site.project)["versions"]}


def test_daily_snapshot_guard(site, pair, monkeypatch, tmp_path):
    from psycopg import errors
    from psycopg.conninfo import make_conninfo

    from tools.recovery import postgres

    password = uuid4().hex
    credential = tmp_path / "receipts"
    credential.write_text(uuid4().hex)
    credential.chmod(0o600)
    monkeypatch.setenv("PG_RECEIPT_PASSWORD_FILE", str(credential))
    for database in (pair.db, pair.other):
        with database.session() as db:
            db.execute(
                sql.SQL("CREATE ROLE wb_backup LOGIN PASSWORD {}").format(sql.Literal(password))
            )
            db.execute(
                sql.SQL("CREATE ROLE wb_receipts LOGIN PASSWORD {}").format(
                    sql.Literal(credential.read_text())
                )
            )
    script = Path(postgres.__file__).with_name("backup.sql").read_text()
    with pair.db.session() as db:
        db.execute(script)
        db.execute("UPDATE recovery_state SET max_age_seconds=1")
    send(site, "protected", b"daily")
    pair.source["snapshot_guard"] = "wb_snapshot_guard"
    with pytest.raises(ValueError, match="backup role"):
        backup.snapshot(pair.source, "admin", "daily")
    dsn = make_conninfo(pair.db.dsn, user="wb_backup", password=password)
    monkeypatch.setenv("PG_DSN", dsn)
    with postgres.connect() as db:
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("UPDATE public.versions SET protected=false")
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("UPDATE public.recovery_state SET verified_point='forged'")
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("UPDATE public.recovery_state SET database_at=now(),issue=NULL")
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("INSERT INTO public.protection_checks DEFAULT VALUES")
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("UPDATE public.protection_checks SET reason=NULL,checked_at=now()")
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("SELECT public.wb_notice('faked',NULL,now(),'[]')")
        with postgres.receipts(db, pair.source) as writer:
            with pytest.raises(errors.InsufficientPrivilege):
                writer.execute("SELECT public.wb_pin('forged',1)")
            with pytest.raises(errors.InsufficientPrivilege):
                writer.execute("SELECT operation FROM public.recovery_state")
            with pytest.raises(errors.InsufficientPrivilege):
                writer.execute("UPDATE public.protection_checks SET reason=NULL")
            with pytest.raises(errors.RaiseException, match="changed recovery operation"):
                writer.execute("SELECT public.wb_notice('unbound',NULL,now(),'[]')")
        with pytest.raises(RuntimeError, match="age policy"):
            postgres.pin(db, "backup-" + uuid4().hex + ":other", 86400, guarded=True)
        with pytest.raises(errors.ObjectNotInPrerequisiteState):
            db.execute("UPDATE public.wb_snapshot_guard SET reserved=0")
        with pytest.raises(ValueError, match="table locks"):
            postgres.check_guard(db, postgres.tables(db), locked=True)
    with pair.db.session() as db:
        db.execute("GRANT UPDATE(checked_at) ON protection_checks TO wb_receipts")
        with pytest.raises(ValueError, match="backup grants"):
            backup.snapshot(pair.source, "writer", "daily")
        db.execute("REVOKE UPDATE(checked_at) ON protection_checks FROM wb_receipts")
        db.execute("GRANT EXECUTE ON FUNCTION wb_notice(text,text,timestamptz,jsonb) TO wb_backup")
        with pytest.raises(ValueError, match="backup role"):
            backup.snapshot(pair.source, "forge", "daily")
        db.execute(
            "REVOKE EXECUTE ON FUNCTION wb_notice(text,text,timestamptz,jsonb) FROM wb_backup"
        )
        db.execute("GRANT UPDATE(state) ON versions TO wb_backup")
        with pytest.raises(ValueError, match="backup grants"):
            backup.snapshot(pair.source, "broad", "daily")
        db.execute("REVOKE UPDATE(state) ON versions FROM wb_backup")
        db.execute("GRANT DELETE ON runs TO wb_backup")
        with pytest.raises(ValueError, match="backup grants"):
            backup.snapshot(pair.source, "delete", "daily")
        db.execute("REVOKE DELETE ON runs FROM wb_backup")
        db.execute("CREATE TABLE new_input (id int)")
        with pytest.raises(ValueError, match="guard view"):
            backup.snapshot(pair.source, "stale", "daily")
        db.execute("DROP TABLE new_input")
        db.execute("ALTER VIEW wb_snapshot_guard RENAME TO original_guard")
        db.execute("CREATE VIEW wb_snapshot_guard AS SELECT id FROM versions")
        db.execute("GRANT UPDATE ON wb_snapshot_guard TO wb_backup")
        with pytest.raises(ValueError, match="guard view"):
            backup.snapshot(pair.source, "updatable", "daily")
        db.execute("DROP VIEW wb_snapshot_guard")
        db.execute("ALTER VIEW original_guard RENAME TO wb_snapshot_guard")
        assert (
            db.execute("SELECT FROM recovery_state WHERE operation IS NOT NULL").fetchone() is None
        )
    assert not (Path(pair.source["records"]) / "recovery.json").exists()
    original = postgres.client

    def inspect(db, command, *args):
        if command == "pg_dump":
            assert db.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"] == (
                "repeatable read"
            )
            with (
                pair.db.session() as other,
                pytest.raises(errors.LockNotAvailable),
                other.transaction(),
            ):
                other.execute("LOCK TABLE versions IN ROW EXCLUSIVE MODE NOWAIT")
        original(db, command, *args)

    with patch.object(postgres, "client", inspect):
        checksum = pair.capture("guarded", "daily")
    assert states(site) == {"protected": "protected"}
    with monkeypatch.context() as restored:
        pair.recover("guarded", checksum, restored)
    with pair.other.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        assert db.execute("SELECT FROM public.wb_snapshot_guard").fetchone() is None
    assert backup.audit(pair.source, "guarded", checksum)["covered"] == 1
    manifest = Vault(pair.source).folder("hdd", "guarded") / "manifest.json"
    manifest.write_bytes(b"damaged")
    for verified, remaining in (("newer", "newer"), ("guarded", None)):
        with pair.db.session() as db:
            db.execute("UPDATE recovery_state SET verified_point=%s,issue=NULL", (verified,))
        with pytest.raises(ValueError):
            backup.audit(pair.source, "guarded", checksum)
        assert states(site) == {"protected": "incomplete"}
        with pair.db.session() as db:
            assert db.execute("SELECT issue,verified_point FROM recovery_state").fetchone() == {
                "issue": "mismatch",
                "verified_point": remaining,
            }
    backup.snapshot(pair.source, "pending", "daily")
    with postgres.connect() as db, postgres.receipts(db, pair.source) as writer:
        op = db.execute("SELECT operation FROM recovery_state").fetchone()["operation"]
        with pytest.raises(errors.InsufficientPrivilege):
            db.execute("SELECT public.wb_notice(%s,NULL,now(),'[]')", (op,))
        with pytest.raises(errors.RaiseException, match="changed recovery operation"):
            writer.execute("SELECT public.wb_notice(%s,NULL,now(),'[]')", (op + "x",))
        with pytest.raises(errors.RaiseException, match="invalid snapshot boundary"):
            writer.execute("SELECT public.wb_notice(%s,NULL,'infinity','[]')", (op,))
    site.call("PUT", "versions/protected/protection?enabled=false")
    site.call("PUT", "versions/protected/protection?enabled=true")
    backup.copy(pair.source, "pending")
    assert states(site) == {"protected": "pending"}


def test_two_disk_daily_supplement(site, pair, monkeypatch):
    send(site, "base", b"saved")
    send(site, "unselected", b"ordinary", protect=False)
    anchor = pair.capture("base", "daily")
    assert states(site) == {"base": "protected", "unselected": "unprotected"}
    time.sleep(1.01)
    with site.db.session() as db:
        assert summary(db, site.project)["database_overdue"]
    ref = send(site, "post", b"later")
    now = pair.capture("later", "daily")
    for label in ("nvme", "hdd"):
        survivor = {"archive": {label: pair.target["archive"][label]}}
        result = backup.verify(survivor, "later", now, survivor=label)
        assert result["database"] == (label == "hdd") and not result["write_authority"]
        modes = {v["version"]: v["mode"] for v in result["versions"]}
        assert modes["unselected"] == "not-copied"
        assert modes["post"] == ("full" if label == "nvme" else "original-required")
    pair.target["archive"] = {"hdd": pair.target["archive"]["hdd"]}
    pair.target["surviving"] = {"s3": pair.source["s3"]}
    recovery = pair.recover("base", anchor, monkeypatch, survivor="hdd")
    with pytest.raises(ValueError, match="daily"):
        recovery.exercise()
    with pair.other.session() as db:
        assert db.execute("SELECT available FROM versions WHERE id='unselected'").fetchone() == {
            "available": False
        }
        db.execute("UPDATE project_members SET access='reader' WHERE subject='alice'")

    def supplement():
        return reconcile(pair.target, "later", now, "lab", "post", survivor="hdd")

    with pytest.raises(ValueError, match="authority"):
        supplement()
    with pair.other.session() as db:
        db.execute("UPDATE project_members SET access='owner' WHERE subject='alice'")
    with pair.other.session() as db:
        origin = db.execute("SELECT origin FROM recovery_state").fetchone()["origin"]
        db.execute("UPDATE recovery_state SET origin=gen_random_uuid()")
    with pytest.raises(ValueError, match="prior, isolated"):
        supplement()
    with pair.other.session() as db:
        db.execute("UPDATE recovery_state SET origin=%s", (origin,))
    assert not supplement()["existing"]
    assert supplement()["existing"]
    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get)) as api:
        restored = Site(api, registry, "lab", site.tokens)
        assert restored.call("GET", "versions/post/members/0?sha256=" + ref["sha256"]) == b"later"
    with pair.other.session() as db:
        db.execute("UPDATE versions SET state='hidden' WHERE id='post'")
    with pytest.raises(ValueError, match="conflict"):
        supplement()


def test_snapshot_pin_cas_and_incremental(site, pair, monkeypatch):
    root = folder(pair.hdd / "original")
    (root / "one.bin").write_bytes(b"source")
    asset = Upload(kind="material", manifest=Manifest(members=(Member.measure(root, "one.bin"),)))
    site.registry.catalog["lab", "fixture", "one"] = Entry(root, asset)
    site.registry.register(
        "lab",
        lambda: User("alice"),
        "material",
        External(library="fixture", entry="one", sha256=asset.manifest.version("material").sha256),
    )
    # A registered candidate can precede the mounted catalog during a rollout.
    # Do not publish a partial point or fall back to a different library.
    pair.configure(site)
    catalog = Path(pair.source["catalog"])
    contents = json.loads(catalog.read_bytes())
    contents["one"]["library"] = "other"
    catalog.write_text(json.dumps(contents))
    with pytest.raises(ValueError, match="missing catalog binding.*lab/fixture/one"):
        backup.snapshot(pair.source, "stale", "data")
    with pair.db.session() as db:
        state = db.execute("SELECT issue,operation FROM recovery_state").fetchone()
        assert state["issue"] == "mismatch" and state["operation"]
    assert backup.abandon(pair.source, "stale")["abandoned"]
    assert (root / "one.bin").read_bytes() == b"source"
    pair.configure(site)
    a = send(site, "a", b"alpha")
    site.call("DELETE", "versions/a")
    with pair.db.session() as db:
        db.execute("UPDATE versions SET grant_until=now()-interval '1 hour'")
    first = pair.capture("first")
    send(site, "shared", b"alpha")
    send(site, "b", b"beta")
    backup.snapshot(pair.source, "second", "data")
    site.call("PUT", "versions/a/protection?enabled=false")
    site.call("DELETE", "versions/material")
    send(site, "late", b"late")
    for key in ("a", "material"):
        with pytest.raises(Conflict, match="suspended"):
            collect(site.registry, "lab", User("alice"), key)
    original = sources.reader
    with monkeypatch.context() as patch:

        def fail(*args):
            def interrupt(*args):
                raise OSError("power loss")

            return interrupt

        patch.setattr(sources, "reader", fail)
        with pytest.raises(OSError):
            backup.copy(pair.source, "second")
    assert sources.reader == original
    assert states(site)["b"] == "incomplete"
    with pytest.raises(Conflict, match="suspended"):
        collect(site.registry, "lab", User("alice"), "a")
    # Only the free block count is simulated. Reuse and repair still read real
    # files and the object comes from the independent S3 service.
    cap = pair.source["capacity"]
    nvme = cap["volumes"]["nvme"]
    hdd = cap["volumes"]["hdd"]
    vault = Vault(pair.source)
    marker = load(Path(pair.source["records"]) / "recovery.json")
    index = vault.index("second", marker["plan"], key="plan.json")
    dump = Member.model_validate(index["database"]["dump"]).verify(vault.folder("hdd", "second"))
    original_dump = dump.read_bytes()
    statvfs = os.statvfs
    ledger = Path(cap["root"]) / "reservations.json"

    def pressure(path):
        fs = statvfs(path)
        if str(path) == nvme["path"]:
            free = nvme["reserve"] + space
        elif str(path) == hdd["path"]:
            # Enough for a final manifest but not a second database dump.
            free = hdd["reserve"] + len(encode(index)) + 65536 + fs.f_frsize
        else:
            return fs
        fields = list(fs)
        fields[4] = free // fs.f_frsize
        return os.statvfs_result(fields)

    with monkeypatch.context() as patch:
        patch.setattr(os, "statvfs", pressure)
        booked = load(ledger)
        space = 0
        dump.write_bytes(b"damaged")
        with pytest.raises(ValueError, match="content mismatch"):
            backup.copy(pair.source, "second")
        assert load(ledger) == booked
        dump.write_bytes(original_dump)
        with pytest.raises(Full, match="headroom"):
            backup.copy(pair.source, "second")
        assert load(ledger) == booked
        space = 4 << 20
        assert space < cap["snapshot"]["nvme"]
        report = backup.copy(pair.source, "second")
        assert not load(ledger)["operations"]
    second = report["sha256"]
    assert report["transfer"] == {"reused": 11, "nvme": 4}
    assert states(site)["a"] == "unprotected" and states(site)["late"] == "pending"
    assert collect(site.registry, "lab", User("alice"), "a") == "released"
    assert collect(site.registry, "lab", User("alice"), "material") == "released"
    backup.retire(pair.source, "first", first)
    with pytest.raises(ValueError, match="retired"):
        backup.verify(pair.source, "first", first)
    backup.verify(pair.target, "second", second)
    # psycopg and pg_restore must resolve to the same target even when PGHOSTADDR
    # overrides the host name and the child starts with a clean environment.
    with pair.other.session() as db, monkeypatch.context() as patch:
        patch.setenv("PGHOSTADDR", db.info.hostaddr)
        patch.setattr(pair, "other", Database(pair.other.dsn.replace("host=db2", "host=127.0.0.1")))
        recovery = pair.recover("second", second, patch)
    monkeypatch.setenv("PG_DSN", pair.other.dsn)
    with pair.other.session() as db:
        versions = db.execute("SELECT id,state FROM versions ORDER BY id").fetchall()
        assert {v["id"]: v["state"] for v in versions} == dict(
            a="hidden", b="ready", material="ready", shared="ready"
        )
        db.execute("SET ROLE recovery_user")
        assert db.execute("SELECT count(*) AS n FROM versions").fetchone()["n"] == 4
    with pair.other.session() as db:
        origin = db.execute("SELECT origin FROM recovery_state").fetchone()["origin"]
        db.execute("UPDATE recovery_state SET origin=gen_random_uuid()")
    with pytest.raises(ValueError, match="target restoration"):
        recovery.exercise()
    with pair.other.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        db.execute("UPDATE recovery_state SET origin=%s", (origin,))
    alternate = dict(
        pair.target,
        capacity=dict(pair.target["capacity"], volumes=pair.source["capacity"]["volumes"]),
    )
    with pytest.raises(ValueError, match="target restoration"):
        Recovery(alternate, "second", second).exercise()

    def no_space(*args):
        raise OSError("exercise record unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("tools.recovery.restore.save", no_space)
        with pytest.raises(OSError):
            recovery.exercise()
    with pair.other.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        assert db.execute("SELECT hold FROM recovery_state").fetchone()["hold"] == "second"
    assert recovery.exercise()["target"] == "isolated"
    with TestClient(create_app(pair.registry(), site.tokens.get)) as api:
        restored = Site(api, pair.registry(), "lab", site.tokens)
        assert restored.call("GET", "versions/shared/members/0?sha256=" + a["sha256"]) == b"alpha"
        assert (
            restored.call(
                "GET", "versions/material/members/0?sha256=" + asset.manifest.members[0].sha256
            )
            == b"source"
        )


def test_target_interrupted_reservation_release(site, pair, monkeypatch):
    send(site, "key", b"restored")
    point = pair.capture("target")
    monkeypatch.setenv("PG_DSN", pair.other.dsn)
    recovery = Recovery(pair.target, "target", point)

    def interrupted(*args, **kwargs):
        raise OSError("interrupted reservation release")

    with monkeypatch.context() as patch:
        patch.setattr(Capacity, "release", interrupted)
        with pytest.raises(OSError):
            recovery.restore()
    assert load(recovery.records.pointer)["pending"]["phase"] == "restore"
    assert (
        "restore-" + point
        in load(Path(pair.target["capacity"]["root"]) / "reservations.json")["operations"]
    )
    with pytest.raises(ValueError, match="target restoration"):
        recovery.exercise()
    with pair.other.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"


def test_recovery_authority_and_interrupted_release(site, pair, monkeypatch):
    source = pair.source
    marker = Path(source["records"]) / "recovery.json"
    ledger = Path(source["capacity"]["root"]) / "reservations.json"
    vault = Vault(source)
    send(site, "key", b"protected")
    backup.snapshot(source, "pinned", "data")
    pair.other.initialize()
    original = load(marker)
    operation = original["operation"]

    def reject(config):
        for command in (backup.copy, backup.abandon):
            with pytest.raises(ValueError, match="source"):
                command(config, "pinned")
        assert load(marker) == original
        assert operation in load(ledger)["operations"]
        assert not any((vault.folder(s, "pinned") / "abandoned.json").exists() for s in vault.sides)

    with monkeypatch.context() as patch:
        patch.setenv("PG_DSN", pair.other.dsn)
        reject(source)
    reject(dict(source, archive=pair.target["archive"]))
    reject(dict(source, capacity=pair.target["capacity"]))
    # Even the correct archive volumes do not authorize a different reservation ledger.
    root = folder(pair.nvme / "other-ledger")
    Capacity(root, source["capacity"]["volumes"]).initialize()
    reject(dict(source, capacity=dict(source["capacity"], root=str(root))))
    save(marker, {k: v for k, v in dict(original, schema=1).items() if k != "source"})
    with pytest.raises(ValueError, match="source"):
        backup.abandon(source, "pinned")
    save(marker, original)
    with pair.db.session() as db:
        assert (
            db.execute("SELECT operation FROM recovery_state").fetchone()["operation"] == operation
        )
        db.execute("UPDATE recovery_state SET operation=NULL")
    with pytest.raises(RuntimeError, match="changed backup"):
        backup.abandon(source, "pinned")
    with pair.db.session() as db:
        db.execute("UPDATE recovery_state SET operation=%s", (operation,))

    def failed(*args, **kwargs):
        raise OSError("interruption")

    with monkeypatch.context() as patch:
        patch.setattr(Capacity, "release", failed)
        with pytest.raises(OSError):
            backup.abandon(source, "pinned")
    assert load(marker)["phase"] == "abandoning" and operation in load(ledger)["operations"]
    assert backup.abandon(source, "pinned")["abandoned"]
    assert not marker.exists() and not load(ledger)["operations"]

    with monkeypatch.context() as patch:
        patch.setattr(backup.postgres, "pin", failed)
        with pytest.raises(OSError):
            backup.snapshot(source, "early", "daily")
    assert load(marker)["phase"] == "pinning"
    assert backup.abandon(source, "early")["abandoned"]

    original_folder = Vault.folder

    def half(self, side, point, *, create=False):
        if side == "hdd" and create:
            raise OSError("interruption")
        return original_folder(self, side, point, create=create)

    with monkeypatch.context() as patch:
        patch.setattr(Vault, "folder", half)
        with pytest.raises(OSError):
            backup.snapshot(source, "half", "daily")
    backup.abandon(source, "half")
    assert all(
        load(vault.folder(side, "half") / "abandoned.json")["point"] == "half"
        for side in vault.sides
    )
    backup.snapshot(source, "full", "daily")
    fast = vault.folder("nvme", "full") / "manifest.json"
    slow = vault.folder("hdd", "full") / "manifest.json"

    def lose_second(path, index):
        if path == slow:
            raise OSError("second manifest interrupted")
        save(path, index)

    with monkeypatch.context() as patch:
        patch.setattr(media, "save", lose_second)
        with pytest.raises(OSError, match="second manifest"):
            backup.copy(source, "full")
    checked = load(marker)
    assert checked["phase"] == "checked"
    original = fast.stat().st_mtime_ns
    booked = load(ledger)
    statvfs = os.statvfs

    def pressure(path):
        fields = list(statvfs(path))
        if Path(path) == slow.parent:
            fields[7] = inodes
        if Path(path) == vault.root("hdd"):
            fields[4] = blocks
        return os.statvfs_result(fields)

    with monkeypatch.context() as patch:
        patch.setattr(os, "statvfs", pressure)
        blocks, inodes = 0, 0
        with pytest.raises(Full, match="inodes"):
            backup.copy(source, "full")
        inodes = 1
        with pytest.raises(Full, match="headroom"):
            backup.copy(source, "full")
    assert load(marker) == checked and load(ledger) == booked and not slow.exists()
    save(ledger, dict(booked, operations={}))
    with pytest.raises(ValueError, match="missing backup reservation"):
        backup.copy(source, "full")
    assert not slow.exists() and load(marker) == checked
    save(ledger, booked)

    with monkeypatch.context() as patch:
        patch.setattr(Capacity, "release", failed)
        with pytest.raises(OSError):
            backup.copy(source, "full")
    archived = load(marker)
    assert original == fast.stat().st_mtime_ns and load(slow) == load(fast)
    assert archived["phase"] == "archived"
    with pair.db.session() as db:
        db.execute("UPDATE recovery_state SET operation='unrelated'")
    with pytest.raises(RuntimeError, match="changed backup"):
        backup.copy(source, "full")
    assert load(marker) == archived and archived["operation"] in load(ledger)["operations"]
    with pair.db.session() as db:
        db.execute("UPDATE recovery_state SET operation=NULL")
    first = backup.copy(source, "full")["sha256"]
    assert first == archived["sha256"] and not load(ledger)["operations"]
    pair.capture("next")
    with Vault(pair.target).lease(), pytest.raises(BlockingIOError):
        backup.retire(source, "full", first)
    assert not marker.exists()
    with monkeypatch.context() as patch:
        patch.setattr(backup, "cleanup", failed)
        with pytest.raises(OSError):
            backup.retire(source, "full", first)
    assert load(marker)["phase"] == "retire"
    with monkeypatch.context() as patch:
        patch.setenv("PG_DSN", pair.other.dsn)
        with pytest.raises(ValueError, match="source"):
            backup.retire(source, "full", first)
    assert backup.retire(source, "full", first)["retired"]


def test_recovery_origin_and_media_isolation(site, pair, monkeypatch):
    source = pair.source
    send(site, "key", b"original")
    expected = pair.capture("current")
    pair.other.initialize()
    for database in (pair.db, pair.other):
        with database.session() as db:
            db.execute("UPDATE recovery_state SET verified_point='current'")
    vault = Vault(source)
    alternate = dict(source, capacity=pair.target["capacity"])
    for side in vault.sides:
        shutil.copytree(vault.root(side), Vault(alternate).root(side), dirs_exist_ok=True)
    # Visibility of identical bytes does not convey authority to mutate either site.
    assert backup.verify(alternate, "current", expected)["covered"] == 1
    evidence = folder(pair.nvme / "evidence")
    receipt = acceptance.record(evidence / "witness.json", {"schema": "unverified"})

    def reject(config):
        with pytest.raises(ValueError, match="source"):
            backup.retire(config, "current", expected)
        with pytest.raises(ValueError, match="source"):
            backup.audit(config, "current", expected)
        with pytest.raises(ValueError, match="source"):
            acceptance.accept(config, "current", expected, evidence, receipt, "alice")

    reject(alternate)
    reject(dict(source, archive=pair.target["archive"]))
    reject(dict(source, records=pair.target["records"]))
    reject(dict(source, site=pair.target["site"]))
    with pytest.raises(ValueError, match="approved digest"):
        backup.audit(source, "current", "f" * 64)
    with pytest.raises(ValueError, match="referenced"):
        backup.retire(source, "current", expected)
    with pytest.raises(ValueError, match="witness"):
        acceptance.accept(source, "current", expected, evidence, receipt, "alice")
    with monkeypatch.context() as patch:
        patch.setenv("PG_DSN", pair.other.dsn)
        reject(source)
        with pytest.raises(ValueError, match="source"):
            backup.snapshot(source, "another", "daily")
    assert not (Path(source["records"]) / "recovery.json").exists()
    legacy = vault.index("current", expected)
    legacy.pop("authority")
    legacy["point"] = "legacy"
    legacy["database"]["boundary"].pop("origin")
    for side in vault.sides:
        vault.folder(side, "legacy", create=True)
    shutil.copyfile(
        vault.folder("hdd", "current") / "database.dump",
        vault.folder("hdd", "legacy") / "database.dump",
    )
    older = vault.persist(legacy, "manifest.json")
    assert not backup.verify(pair.target, "legacy", older)["write_authority"]
    with pytest.raises(ValueError, match="source"):
        backup.audit(source, "legacy", older)
    manifest = vault.folder("hdd", "current") / "manifest.json"
    manifest.write_bytes(b"damaged")
    with monkeypatch.context() as patch:
        patch.setenv("PG_DSN", pair.other.dsn)
        with pytest.raises(ValueError, match="source"):
            backup.audit(source, "current", expected)
    assert states(site)["key"] == "protected"
    for database in (pair.db, pair.other):
        with database.session() as db:
            assert db.execute("SELECT issue,verified_point FROM recovery_state").fetchone() == {
                "issue": None,
                "verified_point": "current",
            }
    with pytest.raises(ValueError):
        backup.audit(source, "current", expected)
    assert states(site)["key"] == "incomplete"
    with pair.db.session() as db:
        assert (
            db.execute("SELECT verified_point FROM recovery_state").fetchone()["verified_point"]
            is None
        )


def test_damage_capacity_and_missing_object(site, pair):
    data = b"recoverable"
    ref = send(site, "key", data)
    first = pair.capture("one", "daily")
    item = upload(data).manifest.members[0]
    vault = Vault(pair.source)
    path = vault.blob("nvme", item)
    path.write_bytes(b"corrupted")
    with pytest.raises(Mismatch):
        backup.audit(pair.source, "one", first)
    assert states(site)["key"] == "incomplete"
    backup.snapshot(pair.source, "repair", "daily")
    key = object_key("lab", "key", upload(data).manifest.digest(), 0)
    client = site.objects.publisher
    client.delete_object(Bucket=site.objects.final, Key=key)
    with pytest.raises(Mismatch):
        backup.copy(pair.source, "repair")
    client.put_object(Bucket=site.objects.final, Key=key, Body=data)
    assert backup.copy(pair.source, "repair")["transfer"] == {"nvme": len(data)}
    assert sha256(path.read_bytes()).hexdigest() == ref["sha256"]
    assert states(site)["key"] == "protected"
    pair.source["capacity"]["snapshot"]["hdd"] = 1 << 60
    with pytest.raises(Full):
        backup.snapshot(pair.source, "insufficient", "daily")
    assert states(site)["key"] == "incomplete"
    backup.abandon(pair.source, "insufficient")
    with site.db.session() as db:
        assert not db.execute("SELECT operation FROM recovery_state").fetchone()["operation"]
    bad = dict(
        pair.target,
        archive=dict(nvme=pair.target["archive"]["nvme"], hdd=pair.target["archive"]["nvme"]),
    )
    with pytest.raises(ValueError, match="physical disk"):
        backup.verify(bad, "one", first)
    manifest = vault.folder("nvme", "one") / "manifest.json"
    manifest.write_bytes(manifest.read_bytes().replace(b"recover", b"Recover"))
    with pytest.raises(ValueError):
        backup.verify(pair.target, "one", first)


def test_active_trial_requires_cpu_and_example_inputs(site, pair, enabled, monkeypatch):
    """A current installation must accept new jobs even when no task has used it yet."""
    from tools.recovery import restore
    from workbench.execution import gates

    row = enabled.model_dump(mode="json")
    row["recipe"] = send(site, "recipe", b"cpu")
    for slot in ("default", "selected"):
        row[slot]["config"]["protocol"] = send(site, slot, slot.encode())
    active = Trial.model_validate_json(json.dumps(row))
    with site.db.session() as db:
        gates.activate(db, active, enabled.digest())
    pair.configure(site, active)
    anchor = pair.capture("installed")
    index = Vault(pair.source).index("installed", anchor)
    business = index["business"]
    assert not business["runs"]
    for key in ("recipe", "default", "selected"):
        for change in (dict(available=False), dict(sha256="0" * 64), dict(kind="weights")):
            versions = [dict(v, **change) if v["id"] == key else v for v in business["versions"]]
            with pytest.raises(ValueError, match="CPU recipe|base trial"):
                restore.trial({}, dict(index, business=dict(business, versions=versions)))
    sources.check_profiles(active.model_copy(update={"recipe": None}), business)

    site.call("DELETE", "versions/recipe")
    with pytest.raises(ValueError, match="CPU recipe"):
        backup.snapshot(pair.source, "withdrawn", "data")
    backup.abandon(pair.source, "withdrawn")
    later = pair.capture("daily", "daily")
    assert states(site)["recipe"] == "protected"
    assert not Vault(pair.source).index("daily", later).get("trial")

    recovery = pair.recover("installed", anchor, monkeypatch)
    recovery.exercise()
    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get, site=recovery.trial)) as api:
        target = Site(api, registry, site.project, site.tokens)
        assert target.call("PUT", "inspections/cpu", row["default"]["config"]["protocol"])["run_id"]
        for slot in ("default", "selected"):
            assert target.call("PUT", "requests/" + slot, row[slot])["run_id"]


def test_paused_run_restore_resume(site, pair, enabled, monkeypatch):
    pair.configure(site, enabled)
    request = site.call("PUT", "requests/one", enabled.default)
    path = "runs/" + request["run_id"]

    def batch(api, index):
        with api.db.session() as db:
            free(db, registered(api, db, "prepare"), "succeeded")
            job = registered(api, db, "device")
            assert job.details["cursor"] == index
            uid = uuid4().hex
            api.tokens["worker"] = Pod(uid)
            bind(db, job.key, job.attempt, uid, False)
            binding = Binding(
                project_id=api.project,
                run_id=request["run_id"],
                attempt_id=job.attempt,
                pod_uid=uid,
                config_sha256=request["config_sha256"],
            )
            ref = prepare(api, binding, index)
            if not index:
                api.call("POST", path + "/actions/pause")
                assert queue.boundary(db, job.key, True, 100) == "paused"
            for _ in range(2):
                assert api.call("POST", f"uploads/part{index}/commit", who="worker") == ref
            free(db, job, "paused" if not index else "succeeded")

    batch(site, 0)
    expected = pair.capture("paused")
    recovery = pair.recover("paused", expected, monkeypatch)
    assert recovery.exercise()["template"] != enabled.digest()
    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get, site=recovery.trial)) as app:
        target = Site(app, registry, "lab", site.tokens)
        assert target.call("GET", path + "/status")["paused"]
        target.call("POST", "uploads/part0/commit", who="worker", code=403)
        target.call("POST", path + "/actions/resume")
        batch(target, 1)
        result = target.call("GET", path)
        assert result["state"] == "completed"
        assert [r["batch"]["results"][0]["native_result"] for r in result["results"]] == [
            "goal_reached",
            "step_limit",
        ]
        assert result["config_sha256"] == request["config_sha256"]
    with TestClient(create_app(registry, site.tokens.get, site=recovery.trial)) as app:
        target = Site(app, registry, "lab", site.tokens)
        assert target.call("PUT", "requests/one", enabled.default) == result

    # Pure validation fixtures. No Pod or device claim is attested by this test.
    run = Run.model_validate_json(json.dumps(result))
    images = {
        p.role: "example@" + "sha256:" + p.image_sha256 for p in run.request.config.participants
    }
    index = dict(
        groups=[dict(type="image", image=ref) for ref in images.values()],
        business=dict(batches=[], runs=[]),
    )
    jobs = [
        dict(
            attempt=r.batch.binding.attempt_id,
            phase="succeeded",
            released=True,
            device=True,
            job_uid=str(i),
            pod_uid=r.batch.binding.pod_uid,
            images=images,
            claim="fixture",
            events={"benchmark": ["first-action", "episode"], "policy": ["forward"]},
        )
        for i, r in enumerate(run.results)
    ]
    acceptance.validate_run(index, run, "lab", jobs, True)
    with pytest.raises(ValueError, match="execution and result"):
        acceptance.validate_run(index, run, "lab", jobs[:-1], True)
    with pytest.raises(ValueError, match="device"):
        acceptance.validate_run(index, run, "lab", [dict(j, claim=None) for j in jobs], True)
    index["business"]["runs"].append(dict(project="lab", id=run.run_id))
    with pytest.raises(ValueError, match="no new"):
        acceptance.validate_run(index, run, "lab", jobs, True)


def test_trajectory_delivery_scope(site, pair, library, enabled, monkeypatch):
    pair.configure(site, enabled)
    review = finish(site, site.call("PUT", "datasets/quality/q", library), "report")
    outputs = []
    for key in ("chosen", "other"):
        body = dict(review=review, indices=[1, 0], name=key)
        run = site.call("PUT", "datasets/export/" + key, body)
        outputs.append(finish(site, run, key))
    site.call("PUT", "versions/chosen/protection?enabled=true&sha256=" + outputs[0]["sha256"])
    anchor = pair.capture("daily", "daily")
    daily = Vault(pair.source).index("daily", anchor)
    included = {item["id"] for item in daily["business"]["coverage"]}
    assert {
        "chosen",
        "report",
        "trajectory-0",
        "trajectory-1",
    } <= included and "other" not in included
    assert states(site)["other"] == "unprotected" and states(site)["chosen"] == "protected"
    business = daily["business"]
    chosen = next(v for v in business["versions"] if v["id"] == "chosen")
    _, rows = addition(business, chosen)
    assert {"runs", "dataset_jobs", "versions", "batches"} <= {table for table, _ in rows}
    job = next(r["run_id"] for table, r in rows if table == "batches")
    with pytest.raises(ValueError, match="whole evaluation session"):
        addition(dict(business, evaluation_runs=[dict(project="lab", run_id=job)]), chosen)
    point = pair.capture("full")
    recovery = pair.recover("full", point, monkeypatch)
    path = Path(pair.target["output"]) / "catalog.json"
    payload = path.read_bytes()
    document = json.loads(payload)
    assert document["objects"] == {
        key: pair.target["s3"][key] for key in ("stage", "final", "prefix")
    }
    assert set(document) == {"format", "objects", "entries"}
    assert "credentials" not in document["objects"]
    assert sources.catalog({"catalog": str(path), "s3": pair.target["s3"]})
    with pytest.raises(ValueError, match="object location"):
        sources.catalog({"catalog": str(path), "s3": dict(pair.target["s3"], prefix="elsewhere")})
    document["objects"]["prefix"] = "elsewhere"
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="restored configuration"):
        recovery.exercise()
    path.write_bytes(payload)
    recovery.exercise()
    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get, site=recovery.trial)) as api:
        restored = Site(api, registry, "lab", site.tokens)
        assert restored.call("GET", "datasets") == site.call("GET", "datasets")
        for output in outputs:
            key = output["version_id"]
            assert (
                restored.call("GET", f"datasets/{key}?sha256=" + output["sha256"])["export"]["name"]
                == key
            )
        root = folder(pair.nvme / "readback")
        for key in ("trajectory-0", "trajectory-1", "report", "chosen", "other"):
            version = restored.call("GET", "versions/" + key)
            if key == "trajectory-0":
                run = restored.call("GET", "runs/" + version["produced_by"])
                (root / "run.json").write_text(json.dumps(run))
                native = run["request"]["sources"][0]
                (root / "native.jsonl").write_bytes(
                    restored.call(
                        "GET",
                        "versions/"
                        + native["version_id"]
                        + "/members/0?sha256="
                        + native["sha256"],
                    )
                )
            for number, member in enumerate(version["manifest"]["members"]):
                data = restored.call(
                    "GET", f"versions/{key}/members/{number}?sha256=" + version["version"]["sha256"]
                )
                assert sha256(data).hexdigest() == member["sha256"]
                if key.startswith("trajectory-"):
                    path = root / Member.model_validate(member).path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)


@pytest.fixture
def site_archive(pair):
    repo = folder(pair.nvme / "repo")

    def git(*args, root=repo, stdin=None):
        identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
        return (
            subprocess.run(
                ["git", "-C", root, *identity, *args], stdin=stdin, capture_output=True, check=True
            )
            .stdout.decode()
            .strip()
        )

    git("init", "-b", "codex/test")
    (repo / "input").write_bytes(b"example")
    git("add", "input")
    git("commit", "-m", "test: fixture")
    git("tag", "v1")
    git("tag", "-am", "annotated", "release")
    git("branch", "retained")
    git("commit", "--allow-empty", "-m", "test: later revision")
    pair.source["repository"] = str(repo)

    def image(alias):
        path = Path("/oci") / alias
        manifest = json.loads((path / "index.json").read_bytes())["manifests"][0]["digest"]
        return "offline/" + alias + "@" + manifest

    uv = image("uv")
    node = image("node")
    layout = pair.nvme / "candidate"
    shutil.copytree("/oci/uv", layout)
    pair.source["images"] = {uv: str(layout)}
    records = Records(pair.source["records"])
    file = dict(root=str(repo), manifest=dict(members=[Member.measure(repo, "input").model_dump()]))
    pair.source["files"] = {
        key: file for key in ("installation", "cluster", "volumes", "network", "certificates")
    }

    def release(ref, trial=None, rollback=None):
        from tools.delivery.admission import roles

        images = {"control": ref, **(roles(trial) if trial else {})}
        builds = {}
        for role, image in images.items():
            path = Path(pair.source["images"][image])
            body = json.loads((path / "blobs/sha256" / image.split(":")[1]).read_bytes())
            builds[role] = records.record(
                "BuildResult", dict(target=role, image=image, config=body["config"]["digest"])
            )
        proof = records.record("Qualification", dict(builds=builds, images=images))
        service = dict(
            account="app",
            secret="cert",
            command=["run"],
            revision="alpha",
            volumes=[dict(name="inputs", hostPath=dict(type="Directory", path="/sample"))],
            mounts=[dict(name="inputs", mountPath="/config", readOnly=True)],
        )
        values = dict(qualification=proof, images=images, services=dict(api=service))
        body = dict(values=values, builds=builds)
        if trial:
            values["runtime"] = dict(template=trial.digest())
            body["target"] = dict(namespace=trial.inputs.namespace)
        current = records.record("Release", body)
        save(
            records.pointer,
            dict(active=current, pending=None, rollback=rollback, tools=dict(current=ref)),
        )
        return current, values, records.read("BuildResult", builds["control"])["config"]

    return git, release, uv, node


def test_site_rollback_installation(pair, site, enabled, site_archive, monkeypatch):
    """Real backup and restore with a second installation unused by any queued run."""
    from workbench.execution import gates

    _, release, uv, node = site_archive
    pair.source["images"][node] = "/oci/node"
    row = enabled.model_dump(mode="json")
    row["packaged"] = True
    row["inputs"]["images"] = dict.fromkeys(row["inputs"]["images"], uv)
    for request in ("default", "selected"):
        for participant in row[request]["config"]["participants"]:
            participant["image_sha256"] = uv.split(":")[1]
    active = Trial.model_validate_json(json.dumps(row))
    with site.db.session() as db:
        gates.activate(db, active, enabled.digest())
    pair.configure(site, active)

    root = Path(pair.source["inputs"])
    (root / "prior").write_bytes(b"old")
    row["inputs"]["files"]["members"] = [Member.measure(root, "prior").model_dump()]
    row["inputs"]["images"]["data"] = node
    previous = Trial.model_validate_json(json.dumps(row))
    rollback, _, _ = release(uv, previous)
    release(uv, active, rollback)
    with pytest.raises(ValueError, match="rollback"):
        backup.snapshot(pair.source, "missing", "site")
    backup.abandon(pair.source, "missing")
    path = pair.nvme / "previous.json"
    path.write_bytes(previous.canonical_bytes())
    pair.source["rollback_trial"] = str(path)
    anchor = pair.capture("both", "site")
    assert backup.verify(pair.target, "both", anchor)["pending_images"] == [node]
    with pytest.raises(ValueError, match="pending image mappings"):
        Recovery(pair.target, "both", anchor)
    root.rename(pair.hdd / "offline")
    path.rename(pair.nvme / "offline.json")

    image = node.replace("offline/", "restored/")
    pair.target["pending_images"] = {node: image}
    target = pair.recover("both", anchor, monkeypatch)
    assert (target.output / "original/prior").read_bytes() == b"old"
    old = target.output / "rollback-trial.json"
    restored = Trial.model_validate_json(old.read_bytes())
    assert restored.inputs.images["data"] == image
    assert restored.inputs.namespace == target.trial.inputs.namespace == "new"
    assert restored.default == previous.default
    old.write_bytes(active.canonical_bytes())
    with pytest.raises(ValueError, match="restored configuration differs"):
        target.exercise()
    old.write_bytes(restored.canonical_bytes())
    assert target.exercise()["template"] == target.trial.digest()
    assert load(target.records.pointer)["exercise"]["rollback_pin"] == restored.digest()
    # Only the registry of an image unique to the rollback release changes.
    switched = restored.model_dump(mode="json")
    switched["inputs"]["images"]["data"] = node
    old.write_text(json.dumps(switched))
    proof = folder(pair.nvme / "witness")
    with pytest.raises(ValueError, match="exercised rollback"):
        acceptance.witness(pair.target, "both", anchor, proof, "lab")
    assert not (proof / "witness.json").exists()


def test_git_and_oci_closure(pair, site, site_archive, monkeypatch):
    git, release, uv, node = site_archive
    repo = Path(pair.source["repository"])
    layout = Path(pair.source["images"][uv])
    _, values, config = release(uv)
    unrelated = folder(pair.nvme / "unrelated")
    git("init", "-b", "other", root=unrelated)
    git("commit", "--allow-empty", "-m", "test: different source", root=unrelated)
    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", str(unrelated / ".git"))
        old = pair.capture("old", "site")
    assert backup.verify(pair.target, "old", old)["git"] == git("rev-parse", "HEAD")
    blob = max((layout / "blobs" / "sha256").iterdir(), key=lambda p: p.stat().st_size)
    blob.unlink()
    with pytest.raises(ValueError, match="missing OCI layer"):
        backup.snapshot(pair.source, "failed", "data")
    backup.abandon(pair.source, "failed")
    pair.source["images"][node] = "/oci/node"
    release(node)
    expected = pair.capture("new", "site")
    guarded = dict(pair.source, infrastructure_images={"db": uv.replace("offline/", "local/")})
    with pytest.raises(ValueError, match="referenced image"):
        backup.retire(guarded, "old", old)
    for key, anchor, role in (("old", old, uv), ("new", expected, node)):
        snapshot = Vault(pair.source).index(key, anchor)
        assert [g["image"] for g in snapshot["groups"] if g["type"] == "image"] == [role]
    with monkeypatch.context() as patch:
        patch.setenv("GIT_ALLOW_PROTOCOL", "")
        patch.setenv("GIT_DIR", str(unrelated / ".git"))
        target = pair.recover("old", old, patch)
    monkeypatch.setenv("PG_DSN", pair.other.dsn)
    restored = target.output / "source.git"
    base = git("rev-parse", "v1")
    head = git("rev-parse", "HEAD")
    assert git("rev-parse", "release", root=restored) == git("rev-parse", "release")

    def rejected():
        with pytest.raises(ValueError, match="Git"):
            target.exercise()
        with pair.other.session() as db:
            assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
            assert db.execute("SELECT hold FROM recovery_state").fetchone()["hold"] == "old"

    git("update-ref", "-d", "refs/tags/v1", root=restored)
    rejected()
    git("update-ref", "refs/tags/v1", base, root=restored)
    git("update-ref", "refs/heads/retained", head, root=restored)
    rejected()
    git("update-ref", "refs/heads/retained", base, root=restored)
    git("update-ref", "--no-deref", "HEAD", base, root=restored)
    rejected()
    git("update-ref", "--no-deref", "HEAD", head, root=restored)

    # Keep all refs and commits intact while removing one reachable file.
    packs = restored / "objects" / "pack"
    saved = pair.nvme / "packs"
    packs.rename(saved)
    packs.mkdir()
    for pack in saved.glob("*.pack"):
        with pack.open("rb") as stream:
            git("unpack-objects", root=restored, stdin=stream)
    oid = git("rev-parse", "HEAD:input")
    missing = restored / "objects" / oid[:2] / oid[2:]
    missing.rename(saved / "blob")
    with monkeypatch.context() as patch:
        patch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(repo / ".git" / "objects"))
        rejected()
    alternates = restored / "objects" / "info" / "alternates"
    alternates.write_text(str(repo / ".git" / "objects") + "\n")
    rejected()
    alternates.unlink()
    (saved / "blob").rename(missing)
    assert target.exercise()["target"] == "isolated"

    root = folder(pair.nvme / "evidence")
    service = values["services"]["api"]
    service["volumes"][0]["hostPath"]["path"] = "/restored"
    values["images"]["control"] = image = uv.replace("offline/", "isolated/")
    pod = dict(
        metadata=dict(
            namespace="target",
            uid="observed",
            labels=dict(app="site-api"),
            annotations={"workbench/config": service["revision"]},
        ),
        spec=dict(
            automountServiceAccountToken=False,
            serviceAccountName="app",
            volumes=service["volumes"],
            containers=[
                dict(
                    name="api",
                    command=["run"],
                    image=image,
                    volumeMounts=service["mounts"],
                    envFrom=[dict(secretRef=dict(name=service["secret"]))],
                )
            ],
        ),
        status=dict(
            phase="Running", containerStatuses=[dict(name="api", ready=True, imageID=config)]
        ),
    )
    acceptance.observe(root, "active", values, dict(items=[pod]))
    retrieved = json.loads((root / "active.json").read_bytes())
    index = Vault(pair.source).index("old", old)
    assert acceptance.release(index, "active", retrieved, None) == {"api": "observed"}
    acceptance.observe(root, "restarted", values, dict(items=[pod]))
    with pytest.raises(ValueError, match="independent API"):
        acceptance.evaluate(index, root, "lab", None)
    retrieved["pods"][0]["image_id"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="image ID"):
        acceptance.release(index, "active", retrieved, None)
    service["mounts"][0]["readOnly"] = False
    acceptance.observe(root, "rollback", values, dict(items=[pod]))
    drift = json.loads((root / "rollback.json").read_bytes())
    with pytest.raises(ValueError, match="runtime or component"):
        acceptance.release(index, "active", dict(drift, slot="active"), None)
    (root / "witness.json").write_bytes(b'{"verified":true}')
    monkeypatch.setenv("PG_DSN", pair.db.dsn)
    with pytest.raises(ValueError, match="unapproved"):
        acceptance.accept(pair.source, "old", old, root, "f" * 64, "alice")


def test_storage_incident_pending_and_committed(pair, site, monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    from tools.recovery.inspection import inspect
    from workbench.execution import gates
    from workbench.storage.objects import PART_SIZE

    send(site, "complete", b"confirmed")
    # Simulate a lost response after conditional completion, before registration.
    client = site.objects.publisher
    data = b"x" * (PART_SIZE + 17)
    for key in ("parts", "merged"):
        site.call("PUT", "uploads/" + key, upload(data))
        site.stage(key, data)
        with monkeypatch.context() as patch:
            operation = "upload_part" if key == "parts" else "complete_multipart_upload"
            original = getattr(client, operation)

            def fail(key=key, original=original, **kwargs):
                if key == "parts" and kwargs["PartNumber"] == 1:
                    return original(**kwargs)
                if key == "merged":
                    original(**kwargs)
                raise EndpointConnectionError(endpoint_url="interrupted")

            patch.setattr(client, operation, fail)
            site.call("POST", "uploads/" + key + "/commit", code=503)
    with pair.db.session() as db:
        gates.maintenance(db, "draining")
        report = inspect(pair.source)
        print("storage", report)
        assert not report["consistent"] and report["committed"] == 1 and not report["invalid"]
        assert sorted(r["state"] for r in report["pending"]) == [
            "incomplete-multipart",
            "merged-unregistered",
        ]
        with pytest.raises(Conflict):
            gates.maintenance(db, "closed")
        with pytest.raises(ValueError, match="pending operations"):
            backup.snapshot(pair.source, "unfinished", "data")
        backup.abandon(pair.source, "unfinished")
        assert (
            db.execute("SELECT count(*) AS n FROM versions WHERE state='ready'").fetchone()["n"]
            == 1
        )
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "draining"
        client.put_object(Bucket=site.objects.final, Key="orphan", Body=b"unregistered")
        assert inspect(pair.source)["unregistered"] == ["orphan"]


def test_default_scope_for_native_batches(pair, site, request_body):
    from tools.recovery.media import files

    from .test_runs import submission

    observed = {}
    for action in ("policy", "operator", "script"):
        cfg = request_body.config
        if action != "policy":
            cfg = cfg.model_copy(
                update=dict(
                    policy=None,
                    action_source=action,
                    participants=tuple(r for r in cfg.participants if r.role == "benchmark"),
                )
            )
        request = request_body.model_copy(update=dict(sources=(), config=cfg))
        run = site.call("PUT", "requests/" + action, request)
        uid = uuid4().hex
        site.tokens["worker"] = Pod(uid)
        binding = Binding(
            project_id="lab",
            run_id=run["run_id"],
            attempt_id="attempt",
            pod_uid=uid,
            config_sha256=run["config_sha256"],
        )
        with site.db.session() as db:
            db.execute("UPDATE runs SET state='running' WHERE id=%s", (run["run_id"],))
            db.execute(
                "INSERT INTO instances VALUES ('lab',%s,'attempt',%s,now()+interval '1 hour')",
                (run["run_id"], uid),
            )
        batch = submission(binding)
        data = [b"score" + action.encode(), b"recording" + action.encode()]
        members = tuple(
            Member(path=path, size=len(payload), sha256=sha256(payload).hexdigest())
            for path, payload in zip(("score.json", "video.mp4"), data, strict=True)
        )
        manifest = Manifest(members=members)
        result = batch.results[0]
        origin = result.source.model_copy(
            update=dict(version=manifest.version(action), member=members[0])
        )
        payload = batch.model_copy(
            update=dict(
                attachments=members,
                results=(result.model_copy(update=dict(source=origin)),),
                checkpoints=tuple(
                    c for c in batch.checkpoints if c.role in {p.role for p in cfg.participants}
                ),
            )
        )
        site.call("PUT", "batches/" + action, payload, who="worker")
        for index, content in enumerate(data):
            site.stage(action, content, index, who="worker")
        site.call("POST", f"uploads/{action}/commit", who="worker")
        observed[action] = states(site)[action]
    assert observed == dict(policy="pending", operator="pending", script="unprotected")
    pair.configure(site)
    anchor = pair.capture("daily", "daily")
    rows = Vault(pair.source).index("daily", anchor)
    chosen = {(g["version"], member.path) for g, _, member in files(rows) if g["type"] == "object"}
    assert chosen == {
        ("policy", "score.json"),
        ("operator", "score.json"),
        ("operator", "video.mp4"),
    }
    site.call("PUT", "versions/policy/protection?enabled=true")
    assert states(site)["policy"] == "pending"


def test_multipart_readback_and_elapsed(pair, site, monkeypatch):
    from workbench.storage.objects import PART_SIZE

    data = b"m" * (PART_SIZE + 1024)
    start = time.perf_counter()
    ref = send(site, "large", data)
    upload_seconds = time.perf_counter() - start
    point = pair.capture("sample")
    path = Vault(pair.source).blob("nvme", upload(data).manifest.members[0])
    with path.open("rb") as stream:
        os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    samples = []
    for _ in range(2):
        start = time.perf_counter()
        assert backup.verify(pair.target, "sample", point)["read"]["nvme"] == len(data)
        samples.append(round(time.perf_counter() - start, 5))
    fault = backup.now()
    start = time.perf_counter()
    target = pair.recover("sample", point, monkeypatch)
    target.exercise()
    restore_seconds = time.perf_counter() - start
    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get)) as api:
        restored = Site(api, registry, "lab", site.tokens)
        assert restored.call("GET", "versions/large/members/0?sha256=" + ref["sha256"]) == data
    print(
        json.dumps(
            dict(
                bytes=len(data),
                seconds=dict(
                    upload=round(upload_seconds, 5),
                    read=samples,
                    restore_and_exercise=round(restore_seconds, 5),
                ),
                fault=fault,
                boundary=target.index["database"]["boundary"]["at"],
            )
        )
    )


def test_daily_restore_preserves_consumed_source_checkpoint(pair, site, monkeypatch):
    from workbench.storage.objects import PART_SIZE

    data = b"j" * PART_SIZE + b"last"
    member = upload(data).manifest.members[0]
    key = object_key("lab", "consumed", upload(data).manifest.digest(), 0)

    # Prior publishers read back a completed upload without clearing its checkpoint.
    def read_only(self, db, key, member, output=None):
        return self.read(key, member, output)

    def checkpoint(db):
        return db.execute(
            """SELECT * FROM transfers JOIN parts USING (object_key)
            WHERE object_key=%s ORDER BY part_no""",
            (key,),
        ).fetchall()

    with monkeypatch.context() as patch:
        patch.setattr(Objects, "confirmed", read_only)
        send(site, "consumed", data)
    with pair.db.session() as db:
        saved = checkpoint(db)
        assert len(saved) == 2 and not site.objects.uploads(key)
    point = pair.capture("consumed", "daily")
    pair.recover("consumed", point, monkeypatch)
    restored = store(pair.target)
    assert restored.read(key, member) and not restored.uploads(key)
    with pair.other.session() as db:
        assert checkpoint(db) == saved
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "closed"
        assert db.execute("SELECT available FROM versions WHERE id='consumed'").fetchone()[
            "available"
        ]


def test_maintenance_reads_restored_prefix(pair, site, monkeypatch):
    from tools.delivery import storage

    data = b"sample from source"
    send(site, "protected", data)
    with pair.db.session() as db:
        db.execute("UPDATE versions SET grant_until=now() - interval '1 second'")
    point = pair.capture("maintenance")
    pair.recover("maintenance", point, monkeypatch)
    manifest = upload(data).manifest
    sample = dict(project="lab", version="protected", manifest=manifest.digest(), index=0)
    settings = pair.target["s3"]
    monkeypatch.setenv("WB_STORAGE_READER", settings["credentials"])
    config = dict(endpoint=settings["endpoint"], stage=settings["stage"], bucket=settings["final"])
    unprefixed = storage.client(config)
    reader = storage.client(dict(config, prefix=settings["prefix"]))
    with pair.other.session() as db:
        assert storage.sample(db, sample, reader)["sha256"] == sha256(data).hexdigest()
        assert storage.review(db, reader)["consistent"]
        # A staging multipart upload is invisible to list_objects_v2. Its key
        # can even match a committed final object without being safe to ignore.
        client = reader.publisher
        key = object_key("lab", "protected", manifest.digest(), 0)
        upload_id = client.create_multipart_upload(Bucket=reader.stage, Key=key)["UploadId"]
        incident = storage.review(db, reader)
        assert incident["staging_multipart"] == [key] and not incident["consistent"]
        client.abort_multipart_upload(Bucket=reader.stage, Key=key, UploadId=upload_id)
        assert storage.review(db, reader)["consistent"]

        with pytest.raises(Conflict, match="sample missing"):
            storage.sample(db, sample, unprefixed)
        assert not storage.review(db, unprefixed)["consistent"]
    with pytest.raises(ValueError):
        storage.client(dict(config, prefix="../bad"))


def test_recover_registered_training_dependency(site, pair, monkeypatch):
    original = send(site, "training", b"curated")
    anchor = pair.capture("before", "daily")
    site.call("PUT", "versions/training/protection?enabled=false")
    data = b"weights"
    candidate = site.call(
        "PUT", "uploads/model", upload(data).model_copy(update={"kind": "weights"})
    )
    site.stage("model", data)
    site.call("POST", "uploads/model/commit")
    declaration = dict(
        version=candidate,
        label="candidate",
        family="pi05",
        source="operator",
        training="selected demonstrations",
        dependencies=[original],
    )
    site.call("PUT", "assets/source", declaration)
    check = site.call("POST", "assets/model/check?sha256=" + candidate["sha256"])
    assert check["valid"]
    backup.snapshot(pair.source, "captured", "daily")
    site.call("PUT", "assets/source", dict(version=original, label="parent", source="sample"))
    captured = backup.copy(pair.source, "captured")["sha256"]
    # The pinned version did not yet include the new provenance of its unselected parent.
    assert states(site)["model"] == "pending"
    later = pair.capture("after", "daily")
    index = Vault(pair.source).index("after", later)
    assert {g["id"] for g in index["business"]["coverage"]} == {"training", "model"}
    assert states(site)["training"] == "unprotected"
    pair.recover("before", anchor, monkeypatch)
    with pytest.raises(ValueError, match="provenance conflict"):
        reconcile(pair.target, "after", later, "lab", "model")
    target = store(pair.target)
    parent = target.destination(
        object_key("lab", "training", upload(b"curated").manifest.digest(), 0)
    )
    target.publisher.put_object(Bucket=target.final, Key=parent, Body=b"changed")
    with pytest.raises(Mismatch):
        reconcile(pair.target, "captured", captured, "lab", "model")
    target.publisher.put_object(Bucket=target.final, Key=parent, Body=b"curated")
    assert not reconcile(pair.target, "captured", captured, "lab", "model")["existing"]
    assert reconcile(pair.target, "captured", captured, "lab", "model")["existing"]
    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get)) as app:
        restored = Site(app, registry, "lab", site.tokens)
        row = restored.call("GET", "assets/model/detail?sha256=" + candidate["sha256"])
        assert row["checked"]["valid"] and row["note"]["training"] == declaration["training"]
        assert row["dependencies"][0]["sha256"] == original["sha256"] and not row["actions"]
        assert (
            restored.call("GET", "versions/model/members/0?sha256=" + candidate["sha256"]) == data
        )


def test_recover_evaluation_installations_and_history(
    pair,
    site,
    enabled,
    staged_evaluation,
    staged_demonstration,
    tmp_path,
    monkeypatch,
):
    """Use the real installers on tiny files. No engine or device work is attested."""
    from contracts.api.evaluation import Choice, Selection
    from tools.delivery.admission import roles
    from tools.recovery import postgres
    from workbench.execution import gates
    from workers.data.prepare import prepare as prepare_inputs

    from .test_assets import note, path
    from .test_evaluations import live, native, selection

    install, entries, original = staged_evaluation
    base = enabled.model_copy(update={"packaged": True})
    with site.db.session() as db:
        gates.activate(db, base, enabled.digest())
    with TestClient(create_app(site.registry, site.tokens.get, site=base)) as api:
        site.api = api
        older = site.call("PUT", "requests/before", base.default)["run_id"]
        site.call("POST", f"runs/{older}/actions/pause")

    profiles = []
    demonstrations = []
    prior_image = "local/prior-twin@sha256:" + sha256(b"prior-twin").hexdigest()
    expected = {"libero": 7, "robotwin": 0, "robocasa": 7}
    for key, seed in expected.items():
        simulation = (
            base.inputs.images["benchmark"]
            if key == "libero"
            else "local/" + key + "@sha256:" + sha256(key.encode()).hexdigest()
        )
        inputs = base.inputs.model_copy(
            update={"images": dict(base.inputs.images, benchmark=simulation)}
        )
        directory = {"libero": "pi05-libero", "robotwin": "pi05-twin", "robocasa": "pi05-casa"}[key]
        template = base.model_copy(update={"inputs": inputs})
        profiles.append(install(template, key, seed, directory))
        plan, stage_demo = staged_demonstration(template, key)
        demonstrations.append(stage_demo())
        if key == "robotwin":
            prior_demo = stage_demo(
                plan.model_copy(
                    update={
                        "simulation": prior_image,
                        "recipe": plan.recipe.model_copy(update={"limit": 90}),
                    }
                )
            )
            old_inputs = inputs.model_copy(
                update={"images": dict(inputs.images, benchmark=prior_image)}
            )
            prior_profile = install(
                template.model_copy(update={"inputs": old_inputs}), key, seed, "pi05-twin-old"
            )
    candidate = Trial.model_validate_json(
        base.model_copy(
            update={"evaluations": tuple(profiles), "production": tuple(demonstrations)}
        ).canonical_bytes()
    )
    # Keep registration and worker inputs on opposite physical disks.
    material = pair.nvme / "staged"
    shutil.copytree(tmp_path, material)
    manifests = {}
    for key, record in entries.items():
        root = material / Path(record["root"]).relative_to(tmp_path)
        asset = Upload.model_validate_json(json.dumps(record["asset"]))
        manifests[key] = asset.manifest
        site.registry.catalog["lab", "trial", key] = Entry(root, asset)
        site.call(
            "PUT",
            f"versions/{key}/external",
            dict(library="trial", entry=key, sha256=asset.manifest.version(key).sha256),
        )
    pair.configure(site, candidate)
    shutil.copytree(original, pair.source["inputs"], dirs_exist_ok=True)
    weights = profiles[0].policy.weights.model_dump()
    scene = profiles[0].environment.model_dump()
    site.call("PUT", "assets/source", note(weights, scene, family="pi05", training="fixture"))
    assert site.call("POST", path(weights, "check"))["valid"]
    # The Twin recipe, worker image and installed policy were replaced during the pause.
    mimic = next(p for p in demonstrations if p.recipe.benchmark == "robocasa")
    previous = base.model_copy(
        update={"production": (mimic, prior_demo), "evaluations": (prior_profile,)}
    )
    with site.db.session() as db:
        gates.activate(db, previous, base.digest())
    with TestClient(create_app(site.registry, site.tokens.get, site=previous)) as api:
        site.api = api
        paused = site.call("PUT", f"production/{mimic.digest()}/pending")["run_id"]
        site.call("POST", f"runs/{paused}/actions/pause")
        prior_run = site.call("PUT", f"production/{prior_demo.digest()}/old")["run_id"]
        site.call("POST", f"runs/{prior_run}/actions/pause")
    with site.db.session() as db:
        gates.activate(db, candidate, previous.digest())

    def choose(profile):
        case = profile.program.scenarios[0]
        return Selection(
            benchmark=profile.program.benchmark,
            binding=candidate.digest(),
            profiles=(profile.digest(),),
            cases=(Choice(group=case.group, task=case.task, seed=case.seed, count=1),),
        )

    with TestClient(create_app(site.registry, site.tokens.get, site=candidate)) as api:
        site.api = api
        with site.db.session() as db:
            job, binding, config = live(site, candidate, db)
            batch = native(tmp_path, binding, config)
            site.call("PUT", "batches/sealed", batch, who="worker")
            for i, member in enumerate(batch.attachments):
                site.stage("sealed", (tmp_path / member.path).read_bytes(), i, who="worker")
            site.call("POST", "uploads/sealed/commit", who="worker")
            free(db, job, "succeeded")
            twin = site.call("PUT", "evaluations/twin", choose(profiles[1]))["runs"][0]
            free(db, registered(site, db, "prepare"), "succeeded")
            site.call("POST", f"runs/{twin}/actions/pause")
            casa = site.call("PUT", "evaluations/casa", choose(profiles[2]))["runs"][0]
            with db.transaction(force_rollback=True):
                db.execute("UPDATE evaluation_runs SET ordinal=3 WHERE run_id=%s", (twin,))
                with pytest.raises(ValueError, match="evaluation run"):
                    postgres.inventory(db, "data")
            with db.transaction(force_rollback=True):
                db.execute("DELETE FROM run_inputs WHERE run_id=%s", (casa,))
                with pytest.raises(ValueError, match="run input"):
                    postgres.inventory(db, "data")
        reports = {k: site.call("GET", "evaluations/" + k) for k in ("session", "twin", "casa")}
        model = site.call("GET", path(weights))
        assert model["runs"][0]["batches"] == 1 and model["checked"]["valid"]
        assert reports["session"]["groups"][0]["valid"] == 1
        assert reports["twin"]["runs"][0]["paused"]

        anchor = pair.capture("matrix")
        # No request has used this production recipe yet.
        unused = next(p for p in demonstrations if p.recipe.benchmark == "robotwin")
        site.call("DELETE", f"versions/{unused.request.config.protocol.version_id}")
        site.call("PUT", f"production/{unused.digest()}/revoked", code=409)
        with pytest.raises(ValueError, match="production version"):
            backup.snapshot(pair.source, "revoked", "data")
        backup.abandon(pair.source, "revoked")

    index = Vault(pair.source).index("matrix", anchor)
    business = index["business"]
    assert len(business["evaluation_runs"]) == 3
    # Even a complete, single-batch run cannot be detached from its selection.
    result = next(v for v in business["versions"] if v["id"] == "sealed")
    assert dict(project="lab", id="sealed", mode="full") in business["coverage"]
    for history in (business, dict(business, evaluation_runs=[])):
        with pytest.raises(ValueError, match="whole evaluation session"):
            addition(history, result)
    sources.check_profiles(previous, business)
    for ref, _ in run_inputs(mimic.request):
        revoked = [
            dict(r, state="hidden") if r["id"] == ref.version_id else r
            for r in business["versions"]
        ]
        with pytest.raises(ValueError, match="production version"):
            sources.check_profiles(previous, dict(business, versions=revoked))
        with pytest.raises(ValueError, match="queued version"):
            sources.check_profiles(base, dict(business, versions=revoked))
    missing = [r for r in business["versions"] if r["id"] != weights["version_id"]]
    with pytest.raises(ValueError, match="evaluation version"):
        sources.check_profiles(candidate, dict(business, versions=missing))
    wrong = choose(profiles[1]).model_copy(update={"profiles": ("0" * 64,)})
    changed = [
        dict(r, selection=wrong.model_dump_json()) if r["request_key"] == "twin" else r
        for r in business["evaluation_sets"]
    ]
    with pytest.raises(ValueError, match="profile not installed"):
        sources.check_profiles(candidate, dict(business, evaluation_sets=changed))
    assert set(index["unarchived_images"]) == {*roles(candidate).values(), prior_image}
    assert backup.verify(pair.target, "matrix", anchor)["pending_images"] == [prior_image]
    with pytest.raises(ValueError, match="pending image mappings"):
        Recovery(pair.target, "matrix", anchor)
    pair.target["pending_images"] = {prior_image: roles(candidate)["worker-sim-robotwin"]}
    with pytest.raises(ValueError, match="pending image digest"):
        Recovery(pair.target, "matrix", anchor)
    pair.target["pending_images"] = {prior_image: prior_image.replace("local/", "restored/")}
    members = [m["path"] for g in index["groups"] if g["type"] == "inputs" for m in g["members"]]
    assert len(members) == len(set(members))
    assert all(
        p.inputs.directory + "/" + p.program.benchmark + "/tiny.xml" in members for p in profiles
    )
    assert {
        "pi05-twin-old/robotwin/tiny.xml",
        "sample-robotwin/robotwin/assets/scene.xml",
        "sample-robocasa/robocasa/objects/scene.xml",
        "sample-robocasa/robocasa/parent.json",
        "sample-robocasa/robocasa/source.hdf5",
    } <= set(members)
    material.rename(pair.nvme / "offline")
    Path(pair.source["inputs"]).rename(pair.hdd / "offline")
    with monkeypatch.context() as patch:
        from types import SimpleNamespace

        patch.setattr(
            os, "statvfs", lambda _: SimpleNamespace(f_files=100, f_favail=1, f_frsize=4096)
        )
        with pytest.raises(Full, match="inodes"):
            Recovery(pair.target, "matrix", anchor)
    target = pair.recover("matrix", anchor, monkeypatch)
    assert target.exercise()["template"] != candidate.digest()
    trial = target.trial
    restored = {p.program.benchmark: p.program.scenarios[0].seed for p in trial.evaluations}
    assert restored == expected
    cache = folder(pair.nvme / "cache")
    for profile in (*trial.evaluations, *trial.production):
        assert prepare_inputs(profile.inputs, target.output / "original", cache) == "prepared"
        assert prepare_inputs(profile.inputs, target.output / "original", cache) == "reused"

    registry = pair.registry()
    with TestClient(create_app(registry, site.tokens.get, site=trial)) as api:
        recovered = Site(api, registry, "lab", site.tokens)
        for key, report in reports.items():
            assert recovered.call("GET", "evaluations/" + key, who="reader") == report
        sealed = Manifest.from_batch(batch).version("sealed")
        for number, member in enumerate(batch.attachments):
            data = recovered.call(
                "GET", f"versions/sealed/members/{number}?sha256={sealed.sha256}", who="reader"
            )
            assert sha256(data).hexdigest() == member.sha256
        assert recovered.call("GET", path(weights)) == model
        assert recovered.call("POST", path(weights, "check"))["valid"]
        assert recovered.call("GET", path(scene))["dependents"] == [
            dict(weights, kind="weights", state="ready")
        ]
        assert recovered.call("GET", f"runs/{twin}/status")["paused"]
        assert recovered.call("GET", f"runs/{paused}/status")["paused"]
        assert recovered.call("PUT", "evaluations/session", selection(candidate))["runs"] == [
            binding.run_id
        ]
        recovered.call("PUT", "evaluations/stale", selection(candidate), code=409)
        with pair.other.session() as db:
            assert len(postgres.inventory(db, "data")["evaluation_sets"]) == 3
            pinned = Trial.model_validate_json(
                db.execute("SELECT site FROM dispatch WHERE run_id=%s", (older,)).fetchone()["site"]
            )
            assert (
                not pinned.evaluations and not pinned.production and pinned.inputs == trial.inputs
            )
            assert db.execute(
                "SELECT pending FROM preparations WHERE run_id=%s", (twin,)
            ).fetchone()["pending"]
            item = registered(recovered, db, "prepare")
            assert (
                item.key == ("lab", casa)
                and item.details["input"] == trial.evaluations[2].inputs.digest()
            )
            free(db, item, "succeeded")
            recovered.call("POST", f"runs/{twin}/actions/resume")
            item = registered(recovered, db, "prepare")
            assert (
                item.key == ("lab", twin)
                and item.details["input"] == trial.evaluations[1].inputs.digest()
            )
            free(db, item, "succeeded")
            for run in (casa, twin):
                recovered.call("POST", f"runs/{run}/actions/pause")
            catalog, resumed = check_production(
                recovered, db, trial, paused, demonstrations, manifests, prior_run, prior_demo
            )
        assert recovered.call("PUT", "evaluations/next", selection(trial))["runs"]
        print(
            json.dumps(
                dict(
                    restored_profiles=restored,
                    restored_production=catalog,
                    resumed_production=resumed,
                    history=len(reports),
                    prepared=len(trial.evaluations),
                )
            )
        )


def check_production(site, db, trial, paused, demonstrations, manifests, prior_run, prior_demo):
    """Read the registered bytes and check the Job specs without starting a cluster."""

    def dispatch(job, demo):
        item = registered(site, db, "prepare")
        assert item.key == (site.project, job) and item.details["input"] == demo.inputs.digest()
        free(db, item, "succeeded")
        item = registered(site, db, "device")
        assert item.key == (site.project, job)
        containers = item.job.body["spec"]["template"]["spec"]["containers"]
        assert {c["name"]: c["image"] for c in containers} == demo.inputs.images
        site.call("POST", f"runs/{job}/actions/pause")
        free(db, item, "paused")

    production = {p.recipe.benchmark: p for p in trial.production}
    catalog = {
        row["id"]: row["digest"] for row in site.call("GET", "production") if not row["reason"]
    }
    assert catalog == {key: p.digest() for key, p in production.items()}
    resumed = production["robocasa"]
    pinned = Trial.model_validate_json(
        db.execute("SELECT site FROM dispatch WHERE run_id=%s", (paused,)).fetchone()["site"]
    )
    assert pinned.production[0] == resumed
    assert pinned.evaluations[0].inputs.directory == "pi05-twin-old"
    assert pinned.evaluations[0].policy.weights != trial.evaluations[1].policy.weights
    old = pinned.production[1]
    assert old.request == prior_demo.request != production["robotwin"].request
    assert old.inputs.namespace == trial.inputs.namespace
    assert old.inputs.images["benchmark"] == prior_demo.inputs.images["benchmark"].replace(
        "local/", "restored/"
    )
    site.call("POST", f"runs/{prior_run}/actions/resume")
    dispatch(prior_run, old)
    site.call("POST", f"runs/{paused}/actions/resume")
    dispatch(paused, resumed)
    for demo in demonstrations:
        key = demo.recipe.benchmark
        for ref, _ in run_inputs(demo.request):
            manifest = manifests[ref.version_id]
            assert manifest.version(ref.version_id) == ref
            for i, member in enumerate(manifest.members):
                data = site.call(
                    "GET",
                    f"versions/{ref.version_id}/members/{i}?sha256={ref.sha256}",
                    who="reader",
                )
                assert sha256(data).hexdigest() == member.sha256
        run = site.call("PUT", f"production/{catalog[key]}/demo-{key}")
        assert run["config_sha256"] == demo.request.config.digest()
        dispatch(run["run_id"], production[key])
    return catalog, resumed.digest()


def test_reviewed_abandonment_never_reopens_or_publishes(pair, site, tmp_path, monkeypatch):
    """An expired transfer must not strand drain after the original instance is lost."""
    from botocore.exceptions import EndpointConnectionError
    from psycopg import Connection, OperationalError

    from tools.delivery.storage import Maintenance, Resolution
    from tools.recovery.inspection import inspect
    from workbench.access import Denied
    from workbench.storage.objects import PART_SIZE

    settings = pair.source
    payload = b"copy independently checked"
    send(site, "sample", payload)
    owner = "alice"
    content = b"x" * PART_SIZE + b"expired pending material"
    ref = site.call("PUT", "uploads/blocked", upload(content))
    site.stage("blocked", content)
    client = site.objects.publisher

    def lose(**kwargs):
        raise EndpointConnectionError(endpoint_url="lost")

    part = client.upload_part
    with monkeypatch.context() as patch:
        patch.setattr(
            client,
            "upload_part",
            lambda **kw: part(**kw) if kw["PartNumber"] == 1 else lose(),
        )
        site.call("POST", "uploads/blocked/commit", code=503)
    send(site, "retiring", b"retiring data", protect=False)
    site.call("DELETE", "versions/retiring")
    with pair.db.session() as db:
        db.execute("UPDATE versions SET grant_until=now()-interval '6 minutes'")
        transfer = db.execute("SELECT * FROM transfers").fetchone()
    key = transfer["object_key"]

    with monkeypatch.context() as patch:
        patch.setattr(site.objects.signer, "delete_object", lose)
        with pytest.raises(EndpointConnectionError):
            collect(site.registry, "lab", User(owner), "retiring")
    policy = dict(
        settings,
        storage=dict(
            instance="lost",
            service="c" * 64,
            observe=["fixture"],
            volume=dict(path=str(pair.nvme), identity=identity(pair.nvme)),
            sample=dict(
                project="lab", version="sample", manifest=upload(payload).manifest.digest(), index=0
            ),
        ),
    )
    approval = None

    def observer(argv, inputs, target, *, context):
        return dict(
            passed=True,
            target=target,
            context=context,
            evidence="isolated sample",
            single_instance=True,
            instance="fresh",
            ready=True,
            writable_volume=True,
            requests_idle=True,
            old_stopped=True,
            bindings_valid=True,
            denial=True,
            logs_reconciled=True,
            authority_reconciled=True,
            references_reconciled=True,
            approval=approval,
        )

    command = Maintenance(policy, pair.db, site.objects, observer)
    assert command.execute("drain", "lost-1") == "draining"
    with pytest.raises(Conflict, match="waiting"):
        command.execute("close", "lost-1")
    path = tmp_path / "review"
    action = tmp_path / "decision"

    def decide(state="pending", user=owner):
        nonlocal approval
        path.write_text(json.dumps(inspect(settings)))
        deleting = state == "deleting"
        version = site.call("GET", "versions/retiring")["version"] if deleting else ref
        request = Resolution.model_validate_json(
            json.dumps(
                dict(
                    site=settings["site"],
                    operation="lost-1",
                    instance="fresh",
                    owner=user,
                    project="lab",
                    version=version,
                    manifest=upload(b"retiring data" if deleting else content).manifest.digest(),
                    state=state,
                    review=sha256(path.read_bytes()).hexdigest(),
                )
            )
        )
        action.write_bytes(request.canonical_bytes())
        approval = request.digest()

    def resolve():
        return command.execute("resolve", "lost-1", attended=True, audit=path, decision=action)

    decide()
    with pytest.raises(ValueError, match="attended"):
        command.execute("resolve", "lost-1", audit=path, decision=action)
    approval = "0" * 64
    with pytest.raises(Conflict, match="independent decision"):
        resolve()
    decide(user="bob")
    with pytest.raises(Denied):
        resolve()
    decide()
    with pytest.raises(Conflict, match="pending submission retained"):
        resolve()
    with pair.db.session() as db:
        db.execute("UPDATE versions SET expires_at=now()-interval '6 minutes' WHERE id='blocked'")
    with pytest.raises(Conflict, match="changed storage review"):
        resolve()
    decide()
    approved = approval
    abort = client.abort_multipart_upload

    def interrupted(**kwargs):
        abort(**kwargs)
        lose()

    with monkeypatch.context() as patch:
        patch.setattr(client, "abort_multipart_upload", interrupted)
        with pytest.raises(EndpointConnectionError):
            resolve()
    assert not site.objects.uploads(key)
    with pytest.raises(Conflict, match="changed storage review"):
        resolve()
    decide("deleting")
    with pytest.raises(Conflict, match="changed storage review"):
        resolve()
    decide("discarding")
    pending = json.loads(path.read_bytes())["pending"]
    assert len(pending) == 1 and pending[0]["state"] == "upload-unknown"
    journal = load(command.store.pointer)
    entry = journal["pending"]["resolutions"][approved]
    assert transfer["upload_id"] not in json.dumps([journal, pending])
    marker = entry.pop("aborting")
    assert marker == pending[0]["checkpoint"]
    save(command.store.pointer, journal)
    with pytest.raises(Conflict, match="changed storage review"):
        resolve()
    entry["aborting"] = marker
    save(command.store.pointer, journal)
    approval = approved
    with pytest.raises(Conflict, match="independent decision"):
        resolve()
    client.put_object(Bucket=site.objects.stage, Key=key, Body=b"damaged")
    decide("discarding")
    with pytest.raises(Conflict, match="changed storage review"):
        resolve()
    client.put_object(Bucket=site.objects.stage, Key=key, Body=content)
    with pair.db.session() as db:
        db.execute("UPDATE transfers SET upload_id='changed'")
        decide("discarding")
        with pytest.raises(Conflict, match="changed storage review"):
            resolve()
        db.execute("UPDATE transfers SET upload_id=%s", (transfer["upload_id"],))

    execute = Connection.execute

    def disconnect(connection, query, *args, **kwargs):
        if query == "DELETE FROM transfers WHERE object_key=%s":
            raise OperationalError("lost before journal cleanup")
        return execute(connection, query, *args, **kwargs)

    decide("discarding")
    with monkeypatch.context() as patch:
        patch.setattr(Connection, "execute", disconnect)
        with pytest.raises(OperationalError, match="journal cleanup"):
            resolve()
    decide("discarding")
    with monkeypatch.context() as patch:
        patch.setattr(client, "delete_object", lose)
        with pytest.raises(EndpointConnectionError):
            resolve()
    with pair.db.session() as db:
        assert not db.execute("SELECT 1 FROM transfers UNION ALL SELECT 1 FROM parts").fetchone()
    with pytest.raises(Conflict, match="changed storage review"):
        resolve()
    decide("discarding")
    assert resolve() == "discarded"
    decide("deleting")
    assert resolve() == "released"
    with pair.db.session() as db:
        assert db.execute("SELECT mode FROM admission").fetchone()["mode"] == "draining"
        rows = db.execute("SELECT id,state FROM versions ORDER BY id").fetchall()
        assert [(r["id"], r["state"]) for r in rows] == [
            ("blocked", "discarded"),
            ("retiring", "released"),
            ("sample", "ready"),
        ]
    assert command.execute("close", "lost-1") == "closed"
    result = inspect(settings)
    assert result["committed"] == 1 and result["consistent"]


def test_parallel_scene_copy_retries_only_checked_content(pair):
    from threading import Barrier, Lock, get_ident
    from types import SimpleNamespace

    source = folder(pair.nvme / "scene")
    rows = []
    for i in range(47):
        name = f"room-{i}"
        (source / name).write_bytes(bytes([i % 45]) * 4096)
        rows.append(Member.measure(source, name).model_dump())
    index = dict(groups=[dict(type="inputs", backup="hdd", members=rows)])
    config = dict(pair.source, inputs=str(source))
    vault = Vault(config)
    reader = sources.reader(config, vault)
    barrier = Barrier(2, timeout=20)
    seen = set()
    lock = Lock()

    def interrupted(group, number, item, out):
        with lock:
            assert item.sha256 not in seen
            seen.add(item.sha256)
        if number < 2:
            barrier.wait()
        reader(group, number, item, out)
        if number == 5:
            raise OSError("injected local read failure")

    total = 45 * 4096
    block = os.statvfs(vault.root("hdd")).f_frsize
    shards = {row["sha256"][:2] for row in rows}
    blobs = vault.root("hdd") / "blobs"
    budget = 45 * (4096 + (-4096 % block) + block) + (1 + len(shards)) * block
    with vault.lease():
        assert vault.needed(index)["hdd"] == budget
        assert not blobs.exists()
        with pytest.raises(Full, match="approved backup peak"):
            vault.copy(index, reader, {"hdd": 3 * block - 1})
        assert not blobs.exists()
        with (
            patch(
                "tools.recovery.media.os.statvfs",
                return_value=SimpleNamespace(f_files=100, f_favail=3, f_frsize=block),
            ),
            pytest.raises(Full, match="inodes"),
        ):
            vault.copy(index, reader, {"hdd": budget})
        assert not blobs.exists()
        with pytest.raises(OSError, match="injected local"):
            vault.copy(index, interrupted, {"hdd": budget})
        assert 2 <= len(seen) < 45
        path = vault.blob("hdd", Member.model_validate(rows[5]))
        assert not path.exists()
        assert not list(path.parent.parent.glob("*/tmp*"))
        first = vault.blob("hdd", Member.model_validate(rows[0]))
        assert first.read_bytes() == bytes(4096)
        reused = dict(groups=[dict(type="inputs", backup="hdd", members=[rows[0]])])
        remaining = vault.needed(reused)
        assert remaining["hdd"] == 0
        first.write_bytes(b"damaged")
        assert vault.needed(reused)["hdd"] == 4096 + (-4096 % block)
        # A previously reusable block can become unreadable after rebudgeting.
        with pytest.raises(Full):
            vault.copy(reused, reader, remaining)
        with pytest.raises(Full):
            vault.copy(index, reader, {"hdd": 4095})
        result = vault.copy(index, reader, {"hdd": budget})
        assert result["hdd"] >= 8192 and result["reused"] and sum(result.values()) == total
        assert vault.copy(index, reader, {"hdd": 0}) == {"reused": total}
        caller = get_ident()

        def object_reader(group, number, item, out):
            assert get_ident() == caller
            out.write(b"other")

        (source / "object").write_bytes(b"other")
        key = Member.measure(source, "object")
        objects = dict(groups=[dict(type="object", backup="hdd", members=[key.model_dump()])])
        charge = vault.needed(objects)["hdd"]
        assert charge == (2 + int(key.sha256[:2] not in shards)) * block
        with pytest.raises(Full, match="approved backup peak"):
            vault.copy(objects, object_reader, {"hdd": charge - 1})
        assert vault.copy(objects, object_reader, {"hdd": charge}) == {"hdd": 5}
        assert vault.blob("hdd", key).read_bytes() == b"other"

        tiny = []
        for i in range(12):
            name = f"tiny-{i}"
            (source / name).write_bytes(i.to_bytes(4, "big"))
            tiny.append(Member.measure(source, name).model_dump())
        scenes = dict(groups=[dict(type="inputs", backup="hdd", members=tiny)])
        peak = vault.needed(scenes)["hdd"]
        with pytest.raises(Full, match="approved backup peak"):
            vault.copy(scenes, reader, {"hdd": peak - 1})
        left = vault.needed(scenes)["hdd"]
        assert 2 * block <= left <= 3 * block
        with (
            patch(
                "tools.recovery.media.os.statvfs",
                return_value=SimpleNamespace(f_files=1, f_favail=0, f_frsize=block),
            ),
            pytest.raises(Full, match="inodes"),
        ):
            vault.copy(scenes, reader, {"hdd": left})
        assert vault.copy(scenes, reader, {"hdd": left}) == {"reused": 44, "hdd": 4}
        assert vault.copy(scenes, reader, {"hdd": 0}) == {"reused": 48}
        with (
            patch(
                "tools.recovery.media.os.statvfs",
                return_value=SimpleNamespace(f_files=100, f_favail=0, f_frsize=block),
            ),
            pytest.raises(Full, match="inodes"),
        ):
            vault.needed(scenes)
        # Each repair releases its temporary inode before the next one starts.
        for broken in tiny[:2]:
            vault.blob("hdd", Member.model_validate(broken)).write_bytes(b"bad")
        with patch(
            "tools.recovery.media.os.statvfs",
            return_value=SimpleNamespace(f_files=100, f_favail=2, f_frsize=block),
        ):
            assert vault.needed(scenes)["hdd"] == 2 * block
            fixed = vault.copy(scenes, reader, {"hdd": 2 * block})
            assert fixed == {"reused": 40, "hdd": 8}
