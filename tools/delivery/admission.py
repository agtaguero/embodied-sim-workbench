"""PostgreSQL steps for a verified application release. Run only on the operator side."""

import argparse
import json
import os
import re
import time
from pathlib import Path

from contracts.api.trial import Trial
from tools.delivery.build import migrations
from workbench.access import Conflict
from workbench.execution import gates


class DrainDeadline(Conflict):
    """The gate is draining and no migration or application update has begun."""


def installed(db):
    """Only a genuinely empty database may lack a gate during first installation."""
    if db.execute("SELECT to_regclass('admission') AS gate").fetchone()["gate"]:
        return True
    if db.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema()"
    ).fetchone():
        raise Conflict("unrecognized database contents")
    return False


def schema(db):
    return [
        r["checksum"] for r in db.execute("SELECT checksum FROM schema_version ORDER BY version")
    ]


def ownership(db, operation, *, claim=False, release=False):
    """Serialize with recovery under the admission row lock, including across restarts."""
    if not db.execute("SELECT to_regclass('recovery_state') AS fence").fetchone()["fence"]:
        # Only migrations from versions before the recovery fence take this path.
        return
    owner = "application:" + operation if operation else None
    row = db.execute("SELECT hold FROM recovery_state FOR UPDATE").fetchone()
    if not row or row["hold"] != owner and not (claim and row["hold"] is None):
        raise Conflict("maintenance ownership changed")
    if claim or release:
        db.execute("UPDATE recovery_state SET hold=%s", (owner if claim else None,))


def close(db, *, first, seconds, operation=None):
    if not installed(db):
        if first:
            return "empty"
        raise Conflict("missing admission gate")
    with db.transaction():
        row = db.execute("SELECT * FROM admission FOR UPDATE").fetchone()
        if (
            not row
            or row["window_id"]
            or (row["mode"] != "open" and not (first and row["mode"] == "closed"))
        ):
            raise Conflict("site already reserved or suspended")
        if row["mode"] == "open":
            gates.maintenance(db, "draining")
        ownership(db, operation, claim=True)
    deadline = time.monotonic() + seconds
    while True:
        try:
            with db.transaction():
                gates.maintenance(db, "closed")
                ownership(db, operation)
            return "closed"
        except Conflict as exc:
            if time.monotonic() >= deadline:
                raise DrainDeadline(str(exc)) from exc
            time.sleep(min(1.0, max(0, deadline - time.monotonic())))


def roles(trial):
    entries = (
        [("libero", trial.inputs)]
        + [(p.recipe.benchmark, p.inputs) for p in trial.production]
        + [(p.program.benchmark, p.inputs) for p in trial.evaluations]
    )
    refs = {}
    for benchmark, bundle in entries:
        for role, image in bundle.images.items():
            name = {
                "benchmark": "worker-sim-" + benchmark,
                "policy": "worker-policy-pi05",
                "data": "worker-data",
            }[role]
            if refs.setdefault(name, image) != image:
                raise Conflict("conflicting worker image bindings")
    return refs


def references(db):
    if not installed(db):
        return []
    rows = db.execute("""SELECT DISTINCT d.site FROM dispatch d JOIN runs r
        ON (d.project,d.run_id)=(r.project,r.id)
        WHERE r.state NOT IN ('completed','cancelled')
        OR EXISTS (SELECT FROM native_jobs j WHERE (j.project,j.run_id)=(d.project,d.run_id)
                   AND j.released IS NULL)""")
    return [roles(Trial.model_validate_json(r["site"])) for r in rows]


def binding(directory, target, images):
    template = target["runtime"].get("template")
    workers = {k: v for k, v in images.items() if k.startswith("worker-")}
    if not workers and not template:
        return None
    if not directory or not re.fullmatch("[a-f0-9]{64}", template or ""):
        raise ValueError("expected approved runtime template")
    path = directory / (template + ".json")
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected immutable template")
    trial = Trial.model_validate_json(path.read_bytes())
    if (
        trial.digest() != template
        or not trial.packaged
        or roles(trial) != workers
        or trial.inputs.namespace != target["namespace"]
    ):
        raise ValueError("template, site or worker image differs")
    return trial


def activate(db, trial, target, previous, *, rollback=False, operation=None):
    """Validate and switch the entire execution template together with reopening."""
    with db.transaction():
        gate = db.execute("SELECT * FROM admission FOR UPDATE").fetchone()
        if not gate or gate["window_id"]:
            raise Conflict("site gate missing or reserved")
        # An idempotent retry after COMMIT may see an already open station.
        ownership(db, operation if gate["mode"] != "open" else None)
        if target.get("schema"):
            actual = schema(db)
            if actual[: len(target["schema"])] != target["schema"]:
                raise Conflict("schema not compatible with this target")
        old = previous and previous["runtime"].get("template")
        expected = trial and trial.digest()
        active = db.execute("SELECT * FROM active_bindings FOR UPDATE").fetchall()
        if (
            len(active) > 1
            or active
            and (not trial or active[0]["project"] != trial.inputs.project)
        ):
            raise Conflict("site contains unrelated project bindings")
        current = active[0]["template"] if active else None
        if current not in (old, expected):
            raise Conflict("site template drift")
        if rollback:
            if current != expected or expected != old:
                raise Conflict("prior template is no longer active")
            references(db)
            return "compatible"
        if gate["mode"] == "draining" and (not previous or current != old or old != expected):
            raise Conflict("release change requires a closed gate")
        if gate["mode"] == "open" and current != expected and not target.get("compatible"):
            raise Conflict("close the gate before changing bindings")
        if trial:
            gates.activate(db, trial, old)
        if gate["mode"] != "open":
            ownership(db, operation, release=True)
            gates.maintenance(db, "open")
        return "open"


def abandon(db, operation):
    """No deployed baseline. Remove only our own hold without opening the site."""
    if not installed(db):
        return "empty"
    with db.transaction():
        row = db.execute("SELECT * FROM admission FOR UPDATE").fetchone()
        if row["mode"] == "open" or row["window_id"]:
            raise Conflict("unexpected active site")
        ownership(db, operation, release=True)
        gates.maintenance(db, "closed")
    return "closed"


def migrate(database, target, *, operation=None):
    from workbench.storage import database as module

    expected = target["schema"]
    if not expected or migrations(Path(module.__file__).parent) != expected:
        raise ValueError("run migrations from the verified control version")
    with database.session() as db, db.transaction():
        if installed(db):
            row = db.execute("SELECT mode FROM admission FOR UPDATE").fetchone()
            if row["mode"] != "closed":
                raise RuntimeError("close the existing gate before migration")
            ownership(db, operation)
    database.initialize(closed=True)
    with database.session() as db, db.transaction():
        row = db.execute("SELECT mode FROM admission FOR UPDATE").fetchone()
        if row["mode"] != "closed" or schema(db) != expected:
            raise Conflict("migration did not establish the expected schema and admission")
        ownership(db, operation, claim=True)
    return expected


def parse_args(parser, argv=None):
    parser.add_argument("action", choices=("closed", "open", "references", "migrate", "rollback"))
    parser.add_argument("--bindings")
    parser.add_argument("--seconds", type=int, default=360)
    args = parser.parse_args(argv)
    if args.action != "references" and args.seconds < 0:
        parser.error("--seconds must be nonnegative")
    if args.bindings is not None:
        if not args.bindings.strip():
            parser.error("expected a nonempty --bindings directory")
        args.bindings = Path(args.bindings)
    return args


def main():
    parser = argparse.ArgumentParser()
    args = parse_args(parser)

    from workbench.storage.database import Database

    database = Database(os.environ["PG_DSN"])
    if args.action == "references":
        with database.session() as db:
            print(json.dumps(dict(passed=True, images=references(db))))
        return
    target = json.loads(os.environ["WB_TARGET"])
    context = json.loads(os.environ["WB_CONTEXT"])
    if context["action"] != args.action or not context["operation"]:
        parser.error("expected a matching site transaction")
    operation = context["operation"]
    if args.action == "migrate":
        evidence = migrate(database, target, operation=operation)
    else:
        with database.session() as db:
            if args.action == "closed":
                try:
                    evidence = close(
                        db,
                        first=context["previous"] is None,
                        seconds=args.seconds,
                        operation=operation,
                    )
                except DrainDeadline as exc:
                    print(json.dumps(dict(passed=False, deferred=True, evidence=str(exc))))
                    return
            elif args.action == "rollback" and context["previous"] is None:
                evidence = abandon(db, operation)
            else:
                trial = binding(args.bindings, target, json.loads(os.environ["WB_IMAGES"]))
                evidence = activate(
                    db,
                    trial,
                    target,
                    context["previous"],
                    rollback=args.action == "rollback",
                    operation=operation,
                )
    print(json.dumps(dict(passed=True, evidence=evidence)))


if __name__ == "__main__":
    main()
