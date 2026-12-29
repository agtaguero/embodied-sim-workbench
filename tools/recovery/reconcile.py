"""Re-register a specifically reviewed post-dump version in a closed, partial target."""

from datetime import datetime

from psycopg import sql
from psycopg.types.json import Jsonb

from contracts.api import CreateRun
from tools.recovery import sources
from tools.recovery.backup import reserve
from tools.recovery.media import directory, exclusive, files
from tools.recovery.postgres import closure, connect
from tools.recovery.restore import Recovery, asset
from workbench.storage.capacity import save


def authorization(db, business, project, actor, owner):
    for subject, allowed in ((owner, {"owner"}), (actor, {"owner", "editor"})):
        original = {
            m["access"]
            for m in business["project_members"]
            if m["project"] == project and m["subject"] == subject
        }
        row = db.execute(
            """SELECT access FROM project_members
            WHERE project=%s AND subject=%s FOR SHARE""",
            (project, subject),
        ).fetchone()
        if not row or row["access"] not in original & allowed:
            raise ValueError("unverified project authority")


def addition(business, version):
    """Only complete, independent new runs can accompany a result. Never recreate a lease."""
    project, key = version["project"], version["id"]
    if not version["batch"]:
        rows = [("versions", version)]
        for table in ("asset_notes", "asset_dependencies", "asset_checks"):
            rows.extend(
                (table, r)
                for r in business.get(table, [])
                if (r["project"], r["version_id"]) == (project, key)
            )
        return version["owner_id"], rows
    batch = next(
        b for b in business["batches"] if (b["project"], b["version_id"]) == (project, key)
    )
    job = (project, batch["run_id"])
    run = next(r for r in business["runs"] if (r["project"], r["id"]) == job)
    # A single result cannot recover the submitted selection, its request key
    # and the ordered links to all runs, even for a one-case evaluation.
    if CreateRun.model_validate_json(run["request"]).config.evaluation or any(
        (r["project"], r["run_id"]) == job for r in business.get("evaluation_runs", ())
    ):
        raise ValueError("restore the whole evaluation session from a data or site snapshot")
    if (
        run["state"] != "completed"
        or run["next_work_id"] is not None
        or sum((b["project"], b["run_id"]) == job for b in business["batches"]) != 1
    ):
        raise ValueError("incomplete or multi-batch history needs review")
    rows = [("runs", run), ("preparations", dict(project=project, run_id=run["id"], pending=False))]
    for table in ("run_inputs", "dataset_jobs"):
        rows.extend((table, r) for r in business[table] if (r["project"], r["run_id"]) == job)
    rows.extend([("versions", version), ("batches", batch)])
    rows.extend(
        ("trajectory_labels", r)
        for r in business["trajectory_labels"]
        if (r["project"], r["version_id"]) == (project, key)
    )
    return run["created_by"], rows


def reconcile(config, point, expected, project, key, *, survivor=None):
    recovery = Recovery(config, point, expected, survivor=survivor)
    index = recovery.index
    records = recovery.records
    with (
        recovery.lease(),
        exclusive(records),
        records.exclusive(reconcile=True, reclaim=True) as state,
        connect() as db,
    ):
        prior = state["pending"]
        if not prior or prior != dict(
            recovery.pending,
            point=prior["point"],
            sha256=prior["sha256"],
            phase="restored",
            origin=recovery.target_origin(db, prior["point"]),
        ):
            raise ValueError("expected the prior, isolated recovery target")
        base = recovery.vault.active(prior["point"], prior["sha256"])
        older = base["database"]["boundary"]
        newer = index["database"]["boundary"]
        if (
            base["scope"] != "daily"
            or base["site"] != index["site"]
            or older["origin"] != newer["origin"]
            or datetime.fromisoformat(older["at"]) >= datetime.fromisoformat(newer["at"])
        ):
            raise ValueError("expected a later index from the same site")
        business = index["business"]
        version = next(
            (r for r in business["versions"] if (r["project"], r["id"]) == (project, key)), None
        )
        if (
            not version
            or not version["protected"]
            or not version["available"]
            or version["state"] != "ready"
            or version["external_entry"]
            or datetime.fromisoformat(version["registered_at"])
            <= datetime.fromisoformat(older["at"])
        ):
            raise ValueError("version absent, withdrawn, external, or incompletely protected")
        actor, rows = addition(business, version)
        if dict(project=project, id=key, mode="full") not in business["coverage"]:
            raise ValueError("incompletely protected version")
        owner = config["approver"]

        dependencies = {ref for _, ref in closure(business, {(project, key): "full"}) if ref != key}

        def provenance(version_id, *, existing=False):
            tables = ("asset_notes", "asset_dependencies") + (("asset_checks",) if existing else ())
            for table in tables:
                if table not in business:
                    continue
                current = db.execute(
                    sql.SQL("""SELECT to_jsonb(t) AS payload FROM {} t
                         WHERE project=%s AND version_id=%s ORDER BY to_jsonb(t)::text FOR SHARE""").format(
                        sql.Identifier(table)
                    ),
                    (project, version_id),
                ).fetchall()
                if [r["payload"] for r in current] != [
                    r
                    for r in business[table]
                    if (r["project"], r["version_id"]) == (project, version_id)
                ]:
                    raise ValueError("registered provenance conflict")

        def validate():
            if not db.execute(
                """SELECT 1 FROM recovery_state CROSS JOIN admission
                WHERE hold=%s AND mode='closed' FOR UPDATE""",
                (prior["point"],),
            ).fetchone():
                raise ValueError("target gate changed")
            authorization(db, business, project, actor, owner)
            for table, row in rows:
                if table == "asset_notes":
                    authorization(db, business, project, row["author"], owner)
            for dependency in sorted(dependencies):
                source = next(
                    v
                    for v in business["versions"]
                    if (v["project"], v["id"]) == (project, dependency)
                )
                if not db.execute(
                    """SELECT 1 FROM versions WHERE project=%s AND id=%s AND sha256=%s
                    AND state=%s AND available FOR SHARE""",
                    (project, dependency, source["sha256"], source["state"]),
                ).fetchone():
                    raise ValueError("verify the missing or different dependency first")
                provenance(dependency)
            prior_version = db.execute(
                """SELECT to_jsonb(v) AS payload FROM versions v
                WHERE project=%s AND id=%s FOR UPDATE""",
                (project, key),
            ).fetchone()
            if prior_version and prior_version["payload"] != version:
                raise ValueError("registration conflict")
            if prior_version:
                provenance(key, existing=True)
            return prior_version is not None

        db.execute("SET TIME ZONE 'UTC'")
        with db.transaction():
            validate()
        checked = set()
        for group, number, member in files(index):
            parent = group.get("version")
            if group.get("project") != project or parent not in dependencies:
                continue
            if group["mode"] != "full":
                raise ValueError("missing full dependency evidence")
            if group["type"] == "object":
                if not recovery.store.read(sources.logical(group, number), member):
                    raise ValueError("missing restored dependency")
            else:
                member.verify(directory(asset(recovery.output, group, config, {})))
            checked.add(parent)
        if checked != dependencies:
            raise ValueError("missing dependency from archive")
        operation = "reconcile-" + expected
        ledger = reserve(config, operation, "restore")
        items = [
            (g, i, m)
            for g, i, m in files(index)
            if g.get("project") == project and g.get("version") == key
        ]
        for group, i, member in items:
            recovery.install(db, group, i, member)
        with db.transaction():
            existing = validate()
            if not existing:
                for table, row in rows:
                    db.execute(
                        sql.SQL("""INSERT INTO {} SELECT *
                        FROM jsonb_populate_record(NULL::{},%s)""").format(
                            sql.Identifier(table), sql.Identifier(table)
                        ),
                        (Jsonb(row),),
                    )
        receipt = dict(
            project=project,
            version=key,
            sha256=version["sha256"],
            point=point,
            manifest=expected,
            approver=owner,
            write_authority=False,
        )
        state.setdefault("supplements", {})[project + "/" + key] = receipt
        save(records.pointer, state)
        ledger.release(operation, confirmed=True)
        return dict(receipt, existing=existing)
