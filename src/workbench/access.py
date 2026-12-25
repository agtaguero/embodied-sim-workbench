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


def member(db, project, actor, permission="read"):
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
    return actor.subject


def instance(db, project, actor, binding: Binding):
    if not isinstance(actor, Pod) or project != binding.project_id or actor.uid != binding.pod_uid:
        raise Denied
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
    return row
