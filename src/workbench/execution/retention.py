"""Execute a specific owner decision. Never infer deletion from age or disk pressure."""

from contracts.api import Manifest
from contracts.artifacts import Batch
from workbench.access import Conflict, member
from workbench.resources.versions import dependents, lookup, references
from workbench.storage.objects import object_key


def collect(registry, project, actor, version_id, *, discard=False, interrupted=None):
    """Discard is a separate operator decision after ruling out recovery and active writers."""
    with registry.database.session(project, version_id) as db:
        # The exclusive snapshot fence waits for in-flight deletions, including
        # S3 cleanup outside the transaction. The durable pin survives a crash.
        db.execute("SELECT pg_advisory_lock_shared(581672)")
        with db.transaction():
            member(db, project, actor, "manage", finishing=interrupted is not None)
            if not db.execute("SELECT 1 FROM recovery_state WHERE operation IS NULL").fetchone():
                raise Conflict("collection suspended for recovery")
            row = lookup(db, project, version_id)
            state = row["state"]
            # A drain allows only a previously reviewed, interrupted transfer.
            if interrupted is not None and (
                interrupted.project != project
                or interrupted.version.version_id != version_id
                or actor.subject != interrupted.owner
                or state not in (("pending", "discarding") if discard else ("deleting",))
                or state != interrupted.state
                or row["sha256"] != interrupted.version.sha256
                or row["external_entry"]
                or Manifest.model_validate_json(row["manifest"]).digest() != interrupted.manifest
                or not db.execute(
                    """SELECT 1 FROM recovery_state CROSS JOIN admission
                           WHERE mode='draining' AND hold=%s AND operation IS NULL FOR SHARE""",
                    ("storage:" + interrupted.operation,),
                ).fetchone()
            ):
                raise Conflict("different interrupted transfer or maintenance owner")
            if state in ("released", "discarded"):
                return state
            if (
                row["grant_until"]
                and not db.execute(
                    "SELECT %s + interval '5 minutes' < now() AS idle", (row["grant_until"],)
                ).fetchone()["idle"]
            ):
                raise Conflict("staging authorization or grace period active")
            pending = state in ("pending", "discarding")
            if pending:
                if (
                    not discard
                    or not db.execute(
                        "SELECT %s + interval '5 minutes' < now() AS expired", (row["expires_at"],)
                    ).fetchone()["expired"]
                ):
                    raise Conflict("pending submission retained")
                if row["batch"]:
                    binding = Batch.model_validate_json(row["batch"]).binding
                    if db.execute(
                        """SELECT 1 FROM instances WHERE project=%s AND run_id=%s
                        AND attempt_id=%s AND pod_uid=%s FOR SHARE""",
                        (project, binding.run_id, binding.attempt_id, binding.pod_uid),
                    ).fetchone():
                        raise Conflict("attempt not released")
            elif discard:
                raise Conflict("already registered")

            remove = state != "ready"
            if remove:
                if row["batch"] and not pending:
                    run_id = Batch.model_validate_json(row["batch"]).binding.run_id
                    finished = db.execute(
                        """SELECT state FROM runs WHERE project=%s AND id=%s
                        AND state IN ('completed','cancelled') FOR SHARE""",
                        (project, run_id),
                    ).fetchone()
                    if (
                        not finished
                        or db.execute(
                            "SELECT 1 FROM instances WHERE project=%s AND run_id=%s FOR SHARE",
                            (project, run_id),
                        ).fetchone()
                    ):
                        raise Conflict("run still active")
                if (
                    row["protected"]
                    or references(db, project, version_id)
                    or dependents(db, project, version_id)
                ):
                    raise Conflict("version retained")
                db.execute(
                    "UPDATE versions SET state=%s WHERE project=%s AND id=%s",
                    ("discarding" if pending else "deleting", project, version_id),
                )
            elif row["staging_cleared"] or row["external_entry"]:
                return state

        if not row["external_entry"]:
            manifest = Manifest.model_validate_json(row["manifest"])
            fingerprint = manifest.digest()
            for index, item in enumerate(manifest.members):
                key = object_key(project, version_id, fingerprint, index)
                if remove:
                    # A conflicting final object is evidence, never a deletion candidate.
                    registry.objects.read(key, item)
                registry.objects.clear(db, key, remove_final=remove)
        if remove:
            state = "discarded" if pending else "released"
        db.execute(
            """UPDATE versions SET state=%s,staging_cleared=true,
                   available=available AND NOT %s,removed_at=CASE WHEN %s THEN now() END
                   WHERE project=%s AND id=%s""",
            (state, remove, remove, project, version_id),
        )
        return state


def schedule(db, project, actor, version_id, *, discard=False):
    """Record a specific operator decision. Never infer consent from age or low disk."""
    owner = member(db, project, actor, "manage")
    lookup(db, project, version_id)
    db.execute(
        """INSERT INTO collection(project,version_id,requested_by,discard) VALUES(%s,%s,%s,%s)
        ON CONFLICT(project,version_id) DO UPDATE SET requested_by=excluded.requested_by,
        discard=excluded.discard,due=clock_timestamp(),reason=NULL""",
        (project, version_id, owner, discard),
    )


def sweep(registry):
    from workbench.access import Denied, User
    from workbench.storage.content import Mismatch

    with registry.database.session() as db:
        row = db.execute("""SELECT * FROM collection WHERE due<=clock_timestamp()
            ORDER BY due LIMIT 1""").fetchone()
        if not row:
            return False
        key = (row["project"], row["version_id"], row["due"])
        try:
            collect(
                registry,
                row["project"],
                User(row["requested_by"]),
                row["version_id"],
                discard=row["discard"],
            )
        except (Conflict, Denied, Mismatch) as exc:
            db.execute(
                """UPDATE collection SET reason=%s,due=clock_timestamp()+interval '1 minute'
                WHERE project=%s AND version_id=%s AND due=%s""",
                (type(exc).__name__, *key),
            )
        else:
            db.execute("DELETE FROM collection WHERE project=%s AND version_id=%s AND due=%s", key)
        return True
