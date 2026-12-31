"""Execute a specific owner decision. Never infer deletion from age or disk pressure."""

from contracts.api import Manifest
from contracts.artifacts import Batch
from workbench.access import Conflict, member
from workbench.execution.gates import require_unbound
from workbench.resources.versions import dependents, lookup, references
from workbench.storage.objects import object_key


def current_request(db, project, version_id, queued):
    # A new request can have the same due time. Compare all intent and retry fields
    # under the row lock both before collection and before acknowledging its result.
    selected = db.execute(
        "SELECT * FROM collection WHERE project=%s AND version_id=%s FOR UPDATE",
        (project, version_id),
    ).fetchone()
    return selected == queued


def collect(
    registry, project, actor, version_id, *, discard=False, interrupted=None, queued=None, site=None
):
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
            if queued is not None:
                if not current_request(db, project, version_id, queued):
                    return state
                # A staging-only request (including a legacy queue entry) can
                # never authorize release after hiding. An explicit release is
                # obsolete if protection changed, even if it was cleared again.
                # Publication may also win against a queued discard. Acknowledge
                # that obsolete decision without clearing staging or final data.
                if state in ("ready", "hidden"):
                    epoch = row["protection_epoch"] if state == "hidden" else None
                    if discard or queued["release_epoch"] != epoch:
                        return state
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
                # An attended drain can only finish the exact deletion
                # already committed and checked against its resolution above.
                if not pending and interrupted is None:
                    require_unbound(db, project, site, row)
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
                    """UPDATE versions SET state=%s,removal_epoch=%s
                    WHERE project=%s AND id=%s""",
                    (
                        "discarding" if pending else "deleting",
                        None if pending else row["protection_epoch"],
                        project,
                        version_id,
                    ),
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


def schedule(db, project, actor, version_id, *, discard=False, release=None, site=None):
    """Record a specific operator decision. Never infer consent from age or low disk."""
    with db.transaction():
        owner = member(db, project, actor, "manage")
        row = lookup(db, project, version_id)
        # A conflicting request must not overwrite an interrupted removal's retry.
        if discard != (row["registered_at"] is None):
            raise Conflict("discard must match an unregistered upload")
        if release is not None and (
            discard
            or row["state"] not in ("hidden", "deleting", "released")
            or release != row["sha256"]
        ):
            raise Conflict("release requires the matching hidden version")
        if row["state"] in ("hidden", "deleting"):
            if release is None:
                raise Conflict("explicit release digest required")
            require_unbound(db, project, site, row)
        epoch = row["protection_epoch"] if release is not None else None
        db.execute(
            """INSERT INTO collection(project,version_id,requested_by,discard,release_epoch)
            VALUES(%s,%s,%s,%s,%s)
            ON CONFLICT(project,version_id) DO UPDATE SET requested_by=excluded.requested_by,
            discard=excluded.discard,release_epoch=excluded.release_epoch,
            due=clock_timestamp(),reason=NULL""",
            (project, version_id, owner, discard, epoch),
        )


def sweep(registry, *, site=None):
    from botocore.exceptions import BotoCoreError, ClientError
    from psycopg import OperationalError

    from workbench.access import Denied, User
    from workbench.storage.content import Mismatch

    with registry.database.session() as db:
        row = db.execute("""SELECT * FROM collection WHERE due<=clock_timestamp()
            AND EXISTS (SELECT FROM admission WHERE mode='open')
            AND EXISTS (SELECT FROM recovery_state WHERE operation IS NULL)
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
                queued=row,
                site=site,
            )
        except (
            Conflict,
            Denied,
            Mismatch,
            BotoCoreError,
            ClientError,
            OSError,
            OperationalError,
        ) as exc:
            reason = type(exc).__name__
        else:
            reason = None
        # collect() has released its session lock. Recheck both fences through
        # the queue mutation. A completed deletion can be retried after reopen.
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock_shared(581672)")
            if (
                not db.execute("SELECT 1 FROM admission WHERE mode='open' FOR SHARE").fetchone()
                or not db.execute("SELECT 1 FROM recovery_state WHERE operation IS NULL").fetchone()
            ):
                return False
            if not current_request(db, row["project"], row["version_id"], row):
                return False
            if reason:
                db.execute(
                    """UPDATE collection SET reason=%s,due=clock_timestamp()+interval '1 minute'
                    WHERE project=%s AND version_id=%s AND due=%s""",
                    (reason, *key),
                )
            else:
                db.execute(
                    "DELETE FROM collection WHERE project=%s AND version_id=%s AND due=%s", key
                )
        return True
