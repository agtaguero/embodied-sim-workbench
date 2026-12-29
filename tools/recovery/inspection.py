"""Read-only comparison after a storage incident. Never retry or publish a submission here."""

from hashlib import sha256

from contracts.api import Manifest
from tools.delivery.records import Records
from tools.recovery import postgres, sources
from tools.recovery.backup import now
from workbench.storage.capacity import digest
from workbench.storage.content import Mismatch
from workbench.storage.objects import object_key


def inventory(client, method, bucket, key):
    return [
        entry
        for page in client.get_paginator(method).paginate(Bucket=bucket)
        for entry in page.get(key, [])
    ]


def staged(client, store, key, member, parts):
    """Verify the complete staging object and the bytes of every checkpointed part."""
    response = client.get_object(Bucket=store.stage, Key=key)
    with response["Body"] as stream:
        checksum = sha256()
        size = 0
        for expected, part in enumerate(parts, 1):
            payload = stream.read(part["size"])
            if (
                part["part_no"] != expected
                or len(payload) != part["size"]
                or sha256(payload).hexdigest() != part["sha256"]
            ):
                return False
            checksum.update(payload)
            size += len(payload)
        while data := stream.read(1024 * 1024):
            checksum.update(data)
            size += len(data)
    return size == member.size and checksum.hexdigest() == member.sha256


def checkpoint(db, key, upload):
    parts = db.execute(
        "SELECT * FROM parts WHERE object_key=%s ORDER BY part_no", (key,)
    ).fetchall()
    return digest([key, upload, parts]), parts


def comparison(db, store):
    client = store.publisher
    final = {o["Key"] for o in inventory(client, "list_objects_v2", store.final, "Contents")}
    stage = {o["Key"] for o in inventory(client, "list_objects_v2", store.stage, "Contents")}
    uploads = {
        (o["Key"], o["UploadId"])
        for o in inventory(client, "list_multipart_uploads", store.final, "Uploads")
    }
    staging_uploads = {
        o["Key"] for o in inventory(client, "list_multipart_uploads", store.stage, "Uploads")
    }
    transfers = {r["object_key"]: r["upload_id"] for r in db.execute("SELECT * FROM transfers")}
    invalid = []
    pending = []
    committed = 0
    for row in db.execute("""SELECT project,id,manifest,state,sha256 FROM versions
        WHERE external_entry IS NULL AND state NOT IN ('released','discarded') ORDER BY project,id"""):
        manifest = Manifest.model_validate_json(row["manifest"])
        if manifest.version(row["id"]).sha256 != row["sha256"]:
            raise ValueError("changed business version")
        for i, item in enumerate(manifest.members):
            key = object_key(row["project"], row["id"], manifest.digest(), i)
            physical = store.destination(key)
            uploaded = transfers.pop(key, None)
            listed = physical in final
            final.discard(physical)
            present = key in stage
            stage.discard(key)
            try:
                found = store.read(key, item)
            except Mismatch:
                invalid.append(dict(key=key, reason="digest"))
                continue
            if listed != found:
                invalid.append(dict(key=key, reason="listing"))
            if row["state"] in ("ready", "hidden"):
                if found and not uploaded:
                    committed += 1
                else:
                    invalid.append(
                        dict(key=key, reason="stale-transfer" if uploaded else "missing")
                    )
                continue
            if row["state"] not in ("pending", "discarding"):
                invalid.append(dict(key=key, reason="deletion-in-progress"))
                continue
            entry = dict(key=key)
            saved = []
            if found:
                state = "merged-unregistered"
            elif uploaded:
                state = "upload-unknown"
                entry["checkpoint"], saved = checkpoint(db, key, uploaded)
                if (physical, uploaded) in uploads:
                    state = "incomplete-multipart"
                    uploads.remove((physical, uploaded))
                    remote = [
                        (r["PartNumber"], r["Size"], r["ETag"])
                        for page in client.get_paginator("list_parts").paginate(
                            Bucket=store.final, Key=physical, UploadId=uploaded
                        )
                        for r in page.get("Parts", [])
                    ]
                    if remote != [(r["part_no"], r["size"], r["etag"]) for r in saved]:
                        invalid.append(dict(key=key, reason="parts"))
            else:
                state = "staged" if present else "reserved"
            if ("checkpoint" in entry and not present) or (
                present and not staged(client, store, key, item, saved)
            ):
                invalid.append(dict(key=key, reason="staging-digest"))
            pending.append(dict(entry, state=state))
    return dict(
        committed=committed,
        pending=pending,
        invalid=invalid,
        unregistered=sorted(final),
        unknown_staging=sorted(stage),
        unknown_multipart=sorted({key for key, _ in uploads}),
        staging_multipart=sorted(staging_uploads),
        unmatched_transfers=sorted(transfers),
    )


def inspect(config):
    records = Records(config["records"])
    with records.exclusive(reconcile=True), postgres.connect() as db:
        return inspect_locked(db, sources.objects(config["s3"]))


def inspect_locked(db, store):
    """Called by a storage operator already holding the site's exclusive lock."""
    gate = db.execute("SELECT mode FROM admission").fetchone()["mode"]
    if gate not in ("draining", "closed"):
        raise ValueError("drain the site before inspecting storage")
    fence = postgres.compare_set(db)
    report = comparison(db, store)
    active = db.execute("""SELECT EXISTS(SELECT FROM instances)
        OR EXISTS(SELECT FROM native_jobs WHERE released IS NULL)
        OR EXISTS(SELECT FROM versions WHERE grant_until>clock_timestamp()) AS active""").fetchone()
    if (
        postgres.compare_set(db) != fence
        or db.execute("SELECT mode FROM admission").fetchone()["mode"] != gate
    ):
        raise ValueError("concurrent activity during inspection")
    report.update(
        schema="storage-review/1",
        active=active["active"],
        gate=gate,
        checked_at=now(),
        boundary=digest(fence),
    )
    report["consistent"] = (
        gate == "closed"
        and not active["active"]
        and not any(
            report[k]
            for k in (
                "invalid",
                "pending",
                "unregistered",
                "unknown_staging",
                "unknown_multipart",
                "staging_multipart",
                "unmatched_transfers",
            )
        )
    )
    return report


def settle(config, project, version, expected):
    """Older publishers kept consumed upload IDs. Reconcile exactly one committed version."""
    import os

    from workbench.storage.database import Database

    records = Records(config["records"])
    store = sources.objects(config["s3"])
    with records.exclusive(), Database(os.environ["PG_DSN"]).session(project, version) as db:
        db.execute("SELECT pg_advisory_lock_shared(581672)")
        row = db.execute(
            """SELECT * FROM versions WHERE project=%s AND id=%s AND sha256=%s
            AND state IN ('ready','hidden') AND external_entry IS NULL AND available
            AND EXISTS(SELECT 1 FROM recovery_state WHERE operation IS NULL AND hold IS NULL)""",
            (project, version, expected),
        ).fetchone()
        if not row:
            raise ValueError("unknown, unavailable or uncommitted version")
        manifest = Manifest.model_validate_json(row["manifest"])
        if manifest.version(version).sha256 != expected:
            raise ValueError("committed version digest mismatch")
        for i, member in enumerate(manifest.members):
            key = object_key(project, version, manifest.digest(), i)
            if not store.confirmed(db, key, member):
                raise Mismatch("missing committed object")
        return dict(
            project=project, version=version, sha256=expected, checked=len(manifest.members)
        )
