"""Trusted operator transitions. A window never grants devices or clears user intent."""

from hashlib import sha256
from pathlib import Path

from contracts import Version
from workbench.access import Conflict


def has_recovery_fence(db):
    """Only an intact pre-006 schema can drain for migration without a recovery row."""
    state = db.execute("""SELECT to_regclass('recovery_state') AS fence,
        to_regclass('schema_version') AS history""").fetchone()
    if state["fence"]:
        return True
    if state["history"]:
        history = db.execute("SELECT * FROM schema_version ORDER BY version").fetchall()
        root = Path(__file__).parents[1] / "storage"
        if 3 <= len(history) < 6 and all(
            row["version"] == i
            and row["checksum"] == sha256((root / f"{i:03d}.sql").read_bytes()).hexdigest()
            for i, row in enumerate(history, 1)
        ):
            return False
    raise Conflict("missing recovery fence or incompatible migration history")


def template_inputs(site):
    """Yield the same immutable input pins for activation, review and retention."""
    from workbench.execution.runs import inputs

    for request in (site.default, site.selected, *(p.request for p in site.production)):
        for ref, _ in inputs(request):
            yield ref, request.config.task.version_id
    for profile in site.evaluations:
        for ref in (
            profile.protocol,
            profile.environment,
            *profile.launches.values(),
            profile.policy.weights,
            profile.policy.normalization,
        ):
            yield ref, profile.protocol.version_id
    if site.recipe:
        yield site.recipe, site.recipe.version_id


def bindings(db, project, site, version):
    current = db.execute(
        "SELECT template FROM active_bindings WHERE project=%s FOR SHARE", (project,)
    ).fetchone()
    if not current:
        return []
    if not site or site.inputs.project != project or site.digest() != current["template"]:
        return None
    return sorted({task for ref, task in template_inputs(site) if ref == version})


def require_unbound(db, project, site, row):
    # Templates bind registered inputs. Independent task results do not
    # require a mounted configuration to be hidden or released.
    if row["kind"] in ("material", "weights"):
        version = Version(version_id=row["id"], sha256=row["sha256"])
        if bindings(db, project, site, version) != []:
            raise Conflict("active template input or binding not verified")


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
        # Admission serializes activation with both hide and the decision
        # to enter deleting. S3 cleanup may still be running after that commit.
        # First installs can precede registration, but retired IDs cannot be reused.
        keys = sorted({ref.version_id for ref, _ in template_inputs(site)})
        if db.execute(
            """SELECT 1 FROM versions WHERE project=%s AND id=ANY(%s)
               AND state IN ('hidden','deleting','released','discarding','discarded') LIMIT 1""",
            (project, keys),
        ).fetchone():
            raise Conflict("template input hidden or retired")
        if old and old["template"] == template:
            return template
        if (
            has_recovery_fence(db)
            and not db.execute("""SELECT 1 FROM recovery_state
            WHERE hold IS NULL OR hold LIKE 'application:%' FOR SHARE""").fetchone()
        ):
            raise Conflict("binding suspended for maintenance")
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
        fenced = has_recovery_fence(db)
        if mode == "closed":
            if gate["mode"] == "open" or gate["window_id"]:
                raise Conflict("drain first")
            # A collector can still be deleting S3 objects outside its transaction.
            # New collectors must pass the admission check after this lock is released.
            if not db.execute("SELECT pg_try_advisory_xact_lock(581672) AS idle").fetchone()[
                "idle"
            ]:
                raise Conflict("waiting for in-flight collection")
            # Application-only maintenance leaves historical downloads available.
            if fenced:
                reader = db.execute("""SELECT pg_try_advisory_xact_lock(581673) AS idle
                    FROM recovery_state WHERE hold LIKE 'storage:%'""").fetchone()
                if reader and not reader["idle"]:
                    raise Conflict("waiting for in-flight storage reads")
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
