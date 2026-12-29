"""Trusted operator transitions. A window never grants devices or clears user intent."""

from workbench.access import Conflict


def activate(db, site, previous=None):
    """Operator CAS after verification. A failed install cannot silently replace a baseline."""
    if not site.recipe:
        raise ValueError("scheduled template required")
    from workbench.benchmarks import evaluation
    from workbench.benchmarks.production import validate

    for item in site.production:
        validate(item)
    for profile in site.evaluations:
        evaluation.validate(profile)
    project = site.inputs.project
    template = site.digest()
    with db.transaction():
        db.execute("SELECT * FROM admission FOR UPDATE")
        old = db.execute(
            "SELECT template FROM active_bindings WHERE project=%s FOR UPDATE", (project,)
        ).fetchone()
        if old and old["template"] == template:
            return template
        if (old and old["template"]) != previous:
            raise Conflict("unexpected active binding")
        db.execute(
            """INSERT INTO active_bindings VALUES (%s,%s)
                    ON CONFLICT(project) DO UPDATE SET template=excluded.template""",
            (project, template),
        )
    return template


def maintenance(db, mode):
    with db.transaction():
        gate = db.execute("SELECT * FROM admission FOR UPDATE").fetchone()
        if mode == "closed":
            if gate["mode"] == "open" or gate["window_id"]:
                raise Conflict("drain first")
            # A collector can still be deleting S3 objects outside its transaction.
            # New collectors must pass the admission check after this lock is released.
            if not db.execute("SELECT pg_try_advisory_xact_lock(581672) AS idle").fetchone()[
                "idle"
            ]:
                raise Conflict("waiting for in-flight collection")
            busy = db.execute("""SELECT 1 WHERE EXISTS(SELECT FROM native_jobs WHERE released IS NULL)
                OR EXISTS(SELECT FROM instances) OR EXISTS(SELECT FROM transfers)
                OR EXISTS(SELECT FROM versions WHERE state IN ('pending','discarding','deleting')
                          OR grant_until>clock_timestamp())""").fetchone()
            if busy:
                raise Conflict("waiting for attempts, uploads or grants")
        if mode not in ("open", "draining", "closed"):
            raise ValueError("unknown gate")
        db.execute("UPDATE admission SET mode=%s", (mode,))


def window(db, operation, *, seconds=None, released=False):
    """Only the delivery tool may end a window, after reconciling candidate claims."""
    with db.transaction():
        row = db.execute("""SELECT *,window_until>clock_timestamp() AS valid
                       FROM admission FOR UPDATE""").fetchone()
        if not operation or row["window_id"] not in (None, operation):
            raise Conflict("another window owns the device")
        if released:
            if row["window_id"] != operation:
                raise Conflict("no matching window")
            db.execute("UPDATE admission SET window_id=NULL,window_until=NULL")
            return "ended"
        if row["mode"] != "open":
            raise Conflict("site in maintenance")
        if row["window_id"] is None:
            if not seconds or not 0 < seconds <= 3600:
                raise Conflict("invalid window lifetime")
            db.execute(
                "UPDATE admission SET window_id=%s,window_until=clock_timestamp()+make_interval(secs=>%s)",
                (operation, seconds),
            )
        elif not row["valid"]:
            return "expired"
        if db.execute("SELECT 1 FROM native_jobs WHERE released IS NULL AND device").fetchone():
            return "draining"
        return "ready"
