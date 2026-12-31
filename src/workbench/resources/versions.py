"""A version becomes referenceable only after verification and a fresh authorization."""

from dataclasses import dataclass
from io import BytesIO

from contracts import Version
from contracts.api import External, Inventory, Manifest, Upload
from contracts.artifacts import Batch
from workbench.access import Conflict, Denied, Missing, Pod, file_read, instance, member
from workbench.datasets import service as datasets
from workbench.execution.gates import require_unbound
from workbench.execution.runs import (
    check_native_document,
    check_sidecar,
    check_submission,
    commit_batch,
)
from workbench.storage.content import Catalog, Mismatch, locate
from workbench.storage.database import Database
from workbench.storage.objects import GRANT_SECONDS, Objects, object_key


def lookup(db, project, version_id):
    row = db.execute(
        "SELECT * FROM versions WHERE project=%s AND id=%s FOR UPDATE", (project, version_id)
    ).fetchone()
    if not row:
        raise Missing
    return row


def references(db, project, version_id):
    return tuple(
        r["run_id"]
        for r in db.execute(
            "SELECT run_id FROM run_inputs WHERE project=%s AND version_id=%s ORDER BY run_id",
            (project, version_id),
        )
    )


def active_input(db, project, version_id):
    # Caller holds the version row lock. Run creation takes FOR SHARE before
    # binding an input, so it cannot add a new reference across this check.
    return (
        db.execute(
            """SELECT 1 FROM run_inputs i JOIN runs r
           ON (r.project,r.id)=(i.project,i.run_id)
           WHERE i.project=%s AND i.version_id=%s
           AND r.state NOT IN ('completed','cancelled') LIMIT 1""",
            (project, version_id),
        ).fetchone()
        is not None
    )


def dependents(db, project, version_id):
    """Business dependencies survive logical hiding, independently of run history."""
    return db.execute(
        """SELECT v.id AS version_id,v.sha256,v.kind,v.state FROM asset_dependencies d
        JOIN versions v ON (v.project,v.id)=(d.project,d.version_id)
        WHERE d.project=%s AND d.dependency=%s AND v.state<>'released' ORDER BY v.id""",
        (project, version_id),
    ).fetchall()


def inventory(db, row):
    if not row["registered_at"]:
        raise Missing
    return Inventory(
        version=Version(version_id=row["id"], sha256=row["sha256"]),
        kind=row["kind"],
        manifest=Manifest.model_validate_json(row["manifest"]),
        external=External.model_validate_json(row["external_entry"])
        if row["external_entry"]
        else None,
        state=row["state"],
        available=row["available"],
        protected=row["protected"],
        referenced_by=references(db, row["project"], row["id"]),
        produced_by=Batch.model_validate_json(row["batch"]).binding.run_id
        if row["batch"]
        else None,
    )


def upload_access(db, project, actor):
    # Do not let an unrelated identity probe the project's reserved upload IDs.
    if isinstance(actor, Pod):
        if not db.execute(
            "SELECT 1 FROM instances WHERE project=%s AND pod_uid=%s AND valid_until > clock_timestamp()",
            (project, actor.uid),
        ).fetchone():
            raise Denied
    else:
        member(db, project, actor, "write")


def authorize_upload(db, project, actor, row):
    if row["external_entry"]:
        raise Denied
    if row["batch"]:
        batch = Batch.model_validate_json(row["batch"])
        if row["registered_at"]:
            instance(db, project, actor, batch.binding)
        else:
            check_submission(db, project, actor, batch, row["id"])
    elif isinstance(actor, Pod) or actor.subject != row["owner_id"]:
        raise Denied
    if not row["registered_at"] and (
        row["state"] != "pending"
        or not db.execute(
            "SELECT %s > clock_timestamp() AS active", (row["expires_at"],)
        ).fetchone()["active"]
    ):
        raise Conflict("upload closed")


def find_member(manifest, index):
    if not 0 <= index < len(manifest.members):
        raise Missing
    return manifest.members[index]


@dataclass(frozen=True)
class Registry:
    database: Database
    catalog: Catalog
    objects: Objects

    def register(
        self, project, identify, version_id, external: External, *, protect=False, kind=None
    ):
        with self.database.session(project, version_id) as db:
            actor = identify()
            with db.transaction():
                member(db, project, actor, "write")
                file_read(db)
                existing = db.execute(
                    "SELECT * FROM versions WHERE project=%s AND id=%s", (project, version_id)
                ).fetchone()
            location = external.model_dump_json()
            if existing and (
                existing["external_entry"] != location or existing["state"] != "ready"
            ):
                raise Conflict("version already bound")
            try:
                entry = locate(self.catalog, project, external)
                if kind and entry.asset.kind != kind:
                    raise Conflict("wrong catalog kind")
                manifest = entry.asset.manifest
                if manifest.version(version_id).sha256 != external.sha256 or (
                    existing
                    and (
                        existing["manifest"] != manifest.model_dump_json()
                        or existing["kind"] != entry.asset.kind
                    )
                ):
                    raise Mismatch
                entry.check(manifest)
            except Mismatch:
                if existing:
                    db.execute(
                        "UPDATE versions SET available=false WHERE project=%s AND external_entry=%s",
                        (project, location),
                    )
                raise
            actor = identify()
            with db.transaction():
                owner = member(db, project, actor, "write")
                db.execute(
                    """INSERT INTO versions
                    (project,id,owner_id,kind,sha256,manifest,external_entry,state,registered_at,protected)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,'ready',now(),%s)
                    ON CONFLICT (project,id) DO UPDATE SET available=true""",
                    (
                        project,
                        version_id,
                        owner,
                        entry.asset.kind,
                        external.sha256,
                        manifest.model_dump_json(),
                        location,
                        protect,
                    ),
                )
                return inventory(db, lookup(db, project, version_id))

    def reserve(self, project, actor, upload_id, request: Upload | Batch):
        batch = request if isinstance(request, Batch) else None
        manifest = Manifest.from_batch(batch) if batch else request.manifest
        kind = "result" if batch else request.kind
        version = manifest.version(upload_id)
        payload = batch.model_dump_json() if batch else None
        with self.database.session(project, upload_id) as db, db.transaction():
            upload_access(db, project, actor)
            row = db.execute(
                "SELECT * FROM versions WHERE project=%s AND id=%s", (project, upload_id)
            ).fetchone()
            if row:
                authorize_upload(db, project, actor, row)
                if (row["kind"], row["manifest"], row["batch"]) != (
                    kind,
                    manifest.model_dump_json(),
                    payload,
                ):
                    raise Conflict("upload already bound")
            else:
                owner = (
                    check_submission(db, project, actor, batch, upload_id)
                    if batch
                    else member(db, project, actor, "write")
                )
                db.execute(
                    """INSERT INTO versions
                     (project,id,owner_id,kind,sha256,manifest,batch,state,expires_at)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',now()+interval '1 day')""",
                    (
                        project,
                        upload_id,
                        owner,
                        kind,
                        version.sha256,
                        manifest.model_dump_json(),
                        payload,
                    ),
                )
            return version

    def grant(self, project, actor, upload_id, index):
        with self.database.session(project, upload_id) as db, db.transaction():
            upload_access(db, project, actor)
            row = lookup(db, project, upload_id)
            authorize_upload(db, project, actor, row)
            if row["state"] != "pending":
                raise Conflict("already committed")
            manifest = Manifest.model_validate_json(row["manifest"])
            item = find_member(manifest, index)
            grant = self.objects.grant(
                object_key(project, upload_id, manifest.digest(), index), item
            )
            db.execute(
                """UPDATE versions SET grant_until=clock_timestamp()+%s * interval '1 second'
                          WHERE project=%s AND id=%s""",
                (GRANT_SECONDS, project, upload_id),
            )
            return grant

    def publish(self, project, identify, upload_id):
        with self.database.session(project, upload_id) as db:
            actor = identify()
            with db.transaction():
                upload_access(db, project, actor)
                row = lookup(db, project, upload_id)
                authorize_upload(db, project, actor, row)
                manifest = Manifest.model_validate_json(row["manifest"])
                version = manifest.version(upload_id)
                if row["registered_at"]:
                    return version
            batch = Batch.model_validate_json(row["batch"]) if row["batch"] else None
            with db.transaction():
                plan = datasets.for_run(db, project, batch.binding.run_id) if batch else None
            labels = []
            payload = None
            sidecars = (
                {r.trajectory.sidecar: r for r in batch.results if r.trajectory} if batch else {}
            )
            documents = (
                {r.work_id + ".json": r for r in batch.results if r.measurement} if batch else {}
            )
            fingerprint = manifest.digest()
            for index, item in enumerate(manifest.members):
                key = object_key(project, upload_id, fingerprint, index)
                if item.path in documents:
                    with BytesIO() as output:
                        self.objects.publish(db, key, item, output)
                        check_native_document(db, batch, documents[item.path], output.getvalue())
                elif item in sidecars or (plan and item.path == "report.json"):
                    with BytesIO() as output:
                        self.objects.publish(db, key, item, output)
                        if plan:
                            payload = output.getvalue()
                        else:
                            result = sidecars[item]
                            side = check_sidecar(db, batch, result, output.getvalue())
                            labels.append(
                                (
                                    upload_id,
                                    result.work_id,
                                    side.parent_id or side.trajectory_id,
                                    side.split,
                                    None,
                                )
                            )
                else:
                    self.objects.publish(db, key, item)
            actor = identify()
            with db.transaction():
                upload_access(db, project, actor)
                row = lookup(db, project, upload_id)
                authorize_upload(db, project, actor, row)
                db.execute(
                    """UPDATE versions SET state='ready',registered_at=now()
                       WHERE project=%s AND id=%s""",
                    (project, upload_id),
                )
                if batch:
                    datasets.register(db, batch, labels, payload)
                    commit_batch(db, project, upload_id, batch)
                return version

    def inspect(self, project, actor, version_id):
        with self.database.session() as db, db.transaction():
            member(db, project, actor)
            return inventory(db, lookup(db, project, version_id))

    def read(self, project, identify, ref: Version, index, output, *, select=None):
        with self.database.session(project, ref.version_id) as db:
            actor = identify()
            with db.transaction():
                member(db, project, actor)
                file_read(db)
                info = inventory(db, lookup(db, project, ref.version_id))
            if info.state != "ready" or not info.available or info.version != ref:
                raise Conflict("unavailable version or digest mismatch")
            item = find_member(info.manifest, index)
            # A windowed download may discard unrequested bytes, but storage
            # still checks the entire member before the second authorization.
            writer = select(item, output) if select else output
            try:
                if info.external:
                    entry = locate(self.catalog, project, info.external)
                    if entry.asset.manifest != info.manifest or info.kind != entry.asset.kind:
                        raise Mismatch
                    entry.read(item, writer)
                elif not self.objects.read(
                    object_key(project, ref.version_id, info.manifest.digest(), index), item, writer
                ):
                    raise Mismatch
                actor = identify()
                with db.transaction():
                    member(db, project, actor)
                output.seek(0)
            except Mismatch:
                db.execute(
                    """UPDATE versions SET available=false WHERE project=%s
                       AND (id=%s OR external_entry=%s)""",
                    (
                        project,
                        ref.version_id,
                        info.external.model_dump_json() if info.external else None,
                    ),
                )
                raise

    def change(
        self, project, actor, version_id, *, protect=None, expected=None, guard=None, site=None
    ):
        with self.database.session(project, version_id) as db, db.transaction():
            member(db, project, actor, "manage")
            row = lookup(db, project, version_id)
            if expected is not None and row["sha256"] != expected:
                raise Conflict("version digest mismatch")
            if row["state"] not in ("ready", "hidden"):
                raise Conflict("version not retained")
            if guard:
                guard(db, row)
            if protect is None:
                require_unbound(db, project, site, row)
                if row["state"] == "ready" and active_input(db, project, version_id):
                    raise Conflict("input still required by an unfinished run")
                db.execute(
                    "UPDATE versions SET state='hidden' WHERE project=%s AND id=%s",
                    (project, version_id),
                )
            else:
                db.execute(
                    """UPDATE versions SET protected=%s,evidence_only=false
                       WHERE project=%s AND id=%s AND (protected<>%s OR evidence_only)""",
                    (protect, project, version_id, protect),
                )
            return inventory(db, lookup(db, project, version_id))
