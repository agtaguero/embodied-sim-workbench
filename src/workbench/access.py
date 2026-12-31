"""Project membership is read inside each transaction. Pod identity comes from the verifier."""

from dataclasses import dataclass

from contracts.execution import Binding


class Conflict(Exception):
    pass


class Missing(Exception):
    pass


class Denied(Exception):
    pass


@dataclass(frozen=True)
class User:
    subject: str


@dataclass(frozen=True)
class Pod:
    uid: str


def member(db, project, actor, permission="read", *, finishing=False):
    if not isinstance(actor, User):
        raise Denied
    row = db.execute(
        """SELECT access FROM project_members
                       WHERE project=%s AND subject=%s FOR SHARE""",
        (project, actor.subject),
    ).fetchone()
    allowed = {
        "read": ("reader", "editor", "owner"),
        "write": ("editor", "owner"),
        "manage": ("owner",),
    }
    if not row or row["access"] not in allowed[permission]:
        raise Denied
    if permission != "read":
        writable(db, finishing=finishing)
    return actor.subject


def instance(db, project, actor, binding: Binding):
    if not isinstance(actor, Pod) or project != binding.project_id or actor.uid != binding.pod_uid:
        raise Denied
    writable(db, finishing=True)
    row = db.execute(
        """SELECT r.* FROM runs r JOIN instances i
            ON (r.project,r.id)=(i.project,i.run_id)
            WHERE r.project=%s AND r.id=%s AND r.config_sha256=%s
            AND i.attempt_id=%s AND i.pod_uid=%s
            FOR UPDATE OF r,i""",
        (project, binding.run_id, binding.config_sha256, binding.attempt_id, actor.uid),
    ).fetchone()
    # A waiter may have spent the rest of its lifetime blocked on the run row.
    if (
        not row
        or not db.execute(
            "SELECT 1 FROM instances WHERE pod_uid=%s AND valid_until > clock_timestamp()",
            (actor.uid,),
        ).fetchone()
    ):
        raise Denied
    member(db, project, User(row["created_by"]), "write", finishing=True)
    return row


def file_read(db):
    # Registry sessions outlive their transactions, including the object transfer
    # and any availability update. Take the lock before checking for a closed gate.
    db.execute("SELECT pg_advisory_lock_shared(581673)")
    if not db.execute("""SELECT 1 FROM admission CROSS JOIN recovery_state
        WHERE mode <> 'closed' OR hold IS NULL OR hold NOT LIKE 'storage:%'""").fetchone():
        raise Conflict("storage in maintenance")


def writable(db, *, finishing=False):
    # Share the state lock through the final mutation, including late callbacks.
    mode = db.execute("SELECT mode FROM admission FOR SHARE").fetchone()["mode"]
    if mode != "open" and not (finishing and mode == "draining"):
        raise Conflict("site in maintenance")
