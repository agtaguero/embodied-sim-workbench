"""Project library. User-supplied provenance never grants execution or filesystem access."""

from contracts.api.assets import Annotation, Decision
from workbench.access import Conflict, Denied, Missing, member
from workbench.execution import retention, runs
from workbench.models import compatibility
from workbench.resources.versions import active_input, dependents, inventory, lookup
from workbench.storage.capacity import digest
from workbench.storage.content import Mismatch, locate
from workbench.storage.objects import object_key

# Include derived dataset inputs in both the cycle check and receipt invalidation.
EDGES = """WITH RECURSIVE edges(child,parent) AS (
    SELECT version_id,dependency FROM asset_dependencies WHERE project=%s
    UNION ALL
    SELECT b.version_id,i.version_id FROM batches b JOIN run_inputs i
      ON (i.project,i.run_id)=(b.project,b.run_id) WHERE b.project=%s
), """


def role(db, project, actor):
    subject = member(db, project, actor)
    return db.execute(
        "SELECT access FROM project_members WHERE project=%s AND subject=%s", (project, subject)
    ).fetchone()["access"]


def listing(registry, project, actor, kind, query, after, limit, show_hidden):
    with registry.database.session() as db, db.transaction():
        access = role(db, project, actor)
        states = ["ready", "hidden", "deleting", "released"] if show_hidden else ["ready"]
        rows = db.execute(
            """SELECT v.id AS version_id,v.sha256,v.state,v.available,v.protected,
            v.registered_at, v.external_entry IS NOT NULL AS external,n.label,n.family
            FROM versions v LEFT JOIN asset_notes n ON (n.project,n.version_id)=(v.project,v.id)
            WHERE v.project=%s AND v.kind=%s AND v.state=ANY(%s)
               AND v.id COLLATE "C" > %s AND strpos(lower(concat_ws(' ',v.id,v.sha256,
                  v.external_entry,n.label,n.source,n.training,n.family,
                  CASE WHEN n.family='pi05' THEN 'π0.5' END)), lower(%s))>0
            ORDER BY v.id COLLATE "C" LIMIT %s""",
            (project, kind, states, after or "", query.strip(), limit + 1),
        ).fetchall()
    return dict(
        access=access,
        items=rows[:limit],
        after=rows[limit - 1]["version_id"] if len(rows) > limit else None,
    )


def catalog(registry, project, actor, kind, query, page, limit):
    with registry.database.session() as db, db.transaction():
        member(db, project, actor, "write")
    entries = []
    for (owner, library, entry), record in sorted(registry.catalog.items()):
        if owner != project or record.asset.kind != kind:
            continue
        manifest = record.asset.manifest
        external = dict(library=library, entry=entry, sha256=manifest.version(entry).sha256)
        if query.strip().lower() not in " ".join(external.values()).lower():
            continue
        entries.append(
            dict(
                external=external,
                count=len(manifest.members),
                size=sum(item.size for item in manifest.members),
            )
        )
    start = page * limit
    return dict(items=entries[start : start + limit], total=len(entries))


def asset(db, project, key, expected):
    row = lookup(db, project, key)
    if row["kind"] not in ("material", "weights") or not row["registered_at"]:
        raise Missing
    if row["sha256"] != expected:
        raise Conflict("version digest changed")
    return row


def annotation(db, project, key):
    note = db.execute(
        """SELECT label,source,family,training,author,submitted_at
                         FROM asset_notes WHERE project=%s AND version_id=%s""",
        (project, key),
    ).fetchone()
    if note:
        note["submitted_at"] = note["submitted_at"].isoformat()
    return note


def linked(db, project, key):
    return db.execute(
        """SELECT v.id AS version_id,v.sha256,v.kind,v.state,v.available
               FROM asset_dependencies d JOIN versions v ON (d.project,d.dependency)=(v.project,v.id)
               WHERE d.project=%s AND d.version_id=%s ORDER BY v.id""",
        (project, key),
    ).fetchall()


def declare(registry, project, actor, note: Annotation):
    key = note.version.version_id
    with registry.database.session(project, key) as db, db.transaction():
        subject = member(db, project, actor, "write")
        # Serialize additions to the same project's dependency graph, including concurrent A->B and B->A.
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (project,))
        row = asset(db, project, key, note.version.sha256)
        if row["owner_id"] != subject and role(db, project, actor) != "owner":
            raise Denied
        if row["state"] != "ready" or not row["available"]:
            raise Conflict("asset unavailable")
        if row["kind"] == "material" and (note.family or note.training):
            raise Conflict("model declaration requires weights")
        if saved := annotation(db, project, key):
            ids = [(n["version_id"], n["sha256"]) for n in linked(db, project, key)]
            if any(
                saved[k] != getattr(note, k) for k in ("label", "source", "family", "training")
            ) or sorted(ids) != [(x.version_id, x.sha256) for x in note.dependencies]:
                raise Conflict("provenance already bound")
            return note.version
        if note.dependencies:
            deps = {d.version_id: d.sha256 for d in note.dependencies}
            parents = db.execute(
                """SELECT id,sha256 FROM versions WHERE project=%s AND id=ANY(%s)
                        AND state='ready' AND available ORDER BY id FOR SHARE""",
                (project, list(deps)),
            ).fetchall()
            if {r["id"]: r["sha256"] for r in parents} != deps:
                raise Conflict("unavailable dependency or digest mismatch")
            if db.execute(
                EDGES
                + """ancestors(id) AS (
                    SELECT unnest(%s::text[]) UNION
                    SELECT e.parent FROM edges e JOIN ancestors a ON a.id=e.child
                ) SELECT 1 FROM ancestors WHERE id=%s""",
                (project, project, list(deps), key),
            ).fetchone():
                raise Conflict("cyclic provenance")
        db.execute(
            """INSERT INTO asset_notes(project,version_id,sha256,label,source,family,training,author)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                project,
                key,
                note.version.sha256,
                note.label,
                note.source,
                note.family,
                note.training,
                subject,
            ),
        )
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO asset_dependencies VALUES(%s,%s,%s)",
                [(project, key, d.version_id) for d in note.dependencies],
            )
        # The previous backup does not contain this provenance. Even if only a
        # parent changed, a protected descendant now needs a fresh closure.
        db.execute(
            EDGES
            + """affected(id) AS (
            SELECT %s::text UNION SELECT e.child FROM edges e JOIN affected a ON a.id=e.parent
        ) UPDATE versions SET protection_epoch=protection_epoch+1 WHERE project=%s
        AND protected AND id IN (SELECT id FROM affected)""",
            (project, project, key, project),
        )
    return note.version


def bindings(db, project, site, version):
    current = db.execute(
        "SELECT template FROM active_bindings WHERE project=%s FOR SHARE", (project,)
    ).fetchone()
    if not current:
        return []
    if not site or site.inputs.project != project or site.digest() != current["template"]:
        return None
    requests = [site.default, site.selected, *(p.request for p in site.production)]
    tasks = {
        request.config.task.version_id
        for request in requests
        if any(ref == version for ref, _ in runs.inputs(request))
    }
    for profile in site.evaluations:
        if version in (
            profile.protocol,
            profile.environment,
            *profile.launches.values(),
            profile.policy.weights,
            profile.policy.normalization,
        ):
            tasks.add(profile.protocol.version_id)
    if site.recipe == version:
        tasks.add(site.recipe.version_id)
    return sorted(tasks)


def review(db, project, row, site, info=None):
    key = row["id"]
    info = info or inventory(db, row)
    dependencies = linked(db, project, key)
    retained_by = dependents(db, project, key)
    bound = bindings(db, project, site, info.version)
    notes = annotation(db, project, key)
    checks = db.execute(
        """SELECT checked_by,checked_at,valid FROM asset_checks
                        WHERE project=%s AND version_id=%s AND sha256=%s""",
        (project, key, row["sha256"]),
    ).fetchone()
    if checks:
        checks["checked_at"] = checks["checked_at"].isoformat()
    flags = db.execute(
        """SELECT (s.operation IS NOT NULL OR s.hold IS NOT NULL) AS recovery,
                 a.mode<>'open' AS maintenance,
                 coalesce(v.grant_until+interval '5 minutes'>=clock_timestamp(),false) AS grant,
                 EXISTS(SELECT FROM collection c WHERE (c.project,c.version_id)=(v.project,v.id)) AS queued
                FROM recovery_state s CROSS JOIN admission a CROSS JOIN versions v
                WHERE v.project=%s AND v.id=%s""",
        (project, key),
    ).fetchone()
    if not flags:
        raise Conflict("cannot establish site status")
    blockers = [key for key, value in flags.items() if value]
    if info.referenced_by or retained_by:
        blockers.append("referenced")
    in_use = info.referenced_by and active_input(db, project, key)
    if in_use:
        blockers.append("active_input")
    if bound is None or bound:
        blockers.append("binding")
    if info.protected:
        blockers.append("protected")
    if not info.available:
        blockers.append("unavailable")
    actions = []
    if info.state in ("ready", "hidden") and not flags["maintenance"]:
        actions.append("unprotect" if info.protected else "protect")
        if info.state == "ready" and bound == [] and not in_use:
            actions.append("hide")
        if info.state == "hidden" and not blockers:
            actions.append("release")
    result = dict(
        inventory=info.model_dump(mode="json"),
        registered_at=row["registered_at"].isoformat(),
        checked=checks,
        note=notes,
        dependencies=dependencies,
        dependents=retained_by,
        bindings=bound,
        blocked=blockers,
        actions=actions,
    )
    result["review"] = digest(dict(project=project, epoch=row["protection_epoch"], observed=result))
    return result


def detail(registry, project, actor, site, key, expected):
    with registry.database.session() as db, db.transaction():
        access = role(db, project, actor)
        row = asset(db, project, key, expected)
        info = inventory(db, row)
        result = review(db, project, row, site, info)
        result["can_declare"] = (
            not result["note"]
            and access != "reader"
            and (access == "owner" or actor.subject == row["owner_id"])
        )
        result["manifest_sha256"] = info.manifest.digest()
        if row["kind"] == "weights":
            result.update(
                candidates=compatibility.candidates(result["manifest_sha256"]),
                runs=compatibility.history(db, project, info.version),
            )
        return result


def decide(registry, project, actor, site, decision: Decision):
    key = decision.version.version_id

    def validate(db, row):
        if row["kind"] not in ("material", "weights"):
            raise Missing
        live = review(db, project, row, site)
        if live["review"] != decision.review or decision.action not in live["actions"]:
            raise Conflict("review the current version, references and protection first")

    if decision.action == "release":
        with registry.database.session(project, key) as db, db.transaction():
            member(db, project, actor, "manage")
            row = asset(db, project, key, decision.version.sha256)
            validate(db, row)
            retention.schedule(db, project, actor, key)
    else:
        protect = None if decision.action == "hide" else decision.action == "protect"
        registry.change(
            project, actor, key, expected=decision.version.sha256, protect=protect, guard=validate
        )
    return decision.version


def check(registry, project, identify, key, expected):
    """Re-read every member with immutable identities. No live credentials leave the control service."""
    with registry.database.session(project, key) as db:
        actor = identify()
        with db.transaction():
            member(db, project, actor, "write")
            row = asset(db, project, key, expected)
            info = inventory(db, row)
            if info.state not in ("ready", "hidden"):
                raise Conflict("version not retained")
        valid = True
        try:
            if info.external:
                entry = locate(registry.catalog, project, info.external)
                if entry.asset.kind != info.kind:
                    raise Mismatch
                entry.check(info.manifest)
            else:
                manifest = info.manifest.digest()
                for i, item in enumerate(info.manifest.members):
                    if not registry.objects.read(object_key(project, key, manifest, i), item):
                        raise Mismatch
        except Mismatch:
            valid = False
        with db.transaction():
            subject = member(db, project, identify(), "write")
            if asset(db, project, key, expected)["state"] != info.state:
                raise Conflict("version changed during verification")
            db.execute(
                """UPDATE versions SET available=%s WHERE project=%s AND
                      (id=%s OR (NOT %s AND external_entry=%s))""",
                (valid, project, key, valid, row["external_entry"]),
            )
            db.execute(
                """INSERT INTO asset_checks VALUES(%s,%s,%s,clock_timestamp(),%s,%s)
                      ON CONFLICT (project,version_id) DO UPDATE SET checked_at=excluded.checked_at,
                      checked_by=excluded.checked_by,valid=excluded.valid""",
                (project, key, expected, subject, valid),
            )
    return dict(version=info.version.model_dump(), valid=valid)
