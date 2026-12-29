"""Project-scoped selections and delivery records. No raw files are decoded here."""

from contracts import Version
from contracts.api import CreateRun
from contracts.api.datasets import Episode, Plan, Report
from contracts.artifacts import Batch
from workbench.access import Conflict, Denied, Missing, Pod, User, member


def episodes(db, project, versions=None):
    # Include preceding batches when deriving the expected row and task indices.
    rows = db.execute(
        """SELECT r.id,r.request,r.config_sha256,v.id AS version_id,v.sha256,v.batch,
                  v.state='ready' AND v.available AS visible
        FROM batches b JOIN versions v ON (v.project,v.id)=(b.project,b.version_id)
        JOIN runs r ON (r.project,r.id)=(b.project,b.run_id)
        WHERE b.project=%s AND (%s::text[] IS NULL OR b.run_id IN
                (SELECT run_id FROM batches WHERE project=%s AND version_id=ANY(%s)))
        AND EXISTS (SELECT 1 FROM jsonb_array_elements(v.batch::jsonb->'results') AS item
                    WHERE item->>'trajectory' IS NOT NULL)
        ORDER BY r.id,b.batch_index""",
        (project, versions, project, versions),
    )
    previous = None
    for row in rows:
        if previous != row["id"]:
            previous = row["id"]
            config = CreateRun.model_validate_json(row["request"]).config
            work = {w.work_id: w for w in config.work}
            offset = 0
            tasks = {}
        batch = Batch.model_validate_json(row["batch"])
        for result in batch.results:
            if not result.trajectory:
                continue
            item = work[result.work_id]
            instruction = result.measurement.instruction if result.measurement else item.instruction
            index = tasks.setdefault(instruction, len(tasks))
            if row["visible"] and (versions is None or row["version_id"] in versions):
                yield Episode(
                    version=Version(version_id=row["version_id"], sha256=row["sha256"]),
                    run_id=row["id"],
                    config_sha256=row["config_sha256"],
                    task=config.task,
                    environment=config.environment,
                    protocol=config.protocol,
                    initial=item.initial_condition,
                    layout=config.layout,
                    instruction=instruction,
                    result=result,
                    offset=offset,
                    task_index=index,
                    images=tuple(m for m in batch.attachments if m.path.startswith("sidecars/")),
                )
            offset += result.steps


def card(e):
    return dict(
        version=e.version,
        work_id=e.result.work_id,
        run_id=e.run_id,
        trajectory_id=e.result.trajectory.trajectory_id,
        instruction=e.instruction,
        robot=e.layout.robot,
        fps=e.layout.fps,
        layout=e.layout.digest(),
        steps=e.result.steps,
        native_result=e.result.native_result,
    )


def catalog(db, project, actor):
    member(db, project, actor)
    items = [card(e) for e in episodes(db, project)]
    jobs = []
    for row in db.execute(
        """SELECT j.run_id,j.plan,v.id,v.sha256,v.protected FROM dataset_jobs j
        JOIN batches b USING(project,run_id)
        JOIN versions v ON (v.project,v.id)=(b.project,b.version_id)
        WHERE j.project=%s AND v.state='ready' AND v.available AND j.report IS NOT NULL
        ORDER BY v.registered_at DESC""",
        (project,),
    ):
        plan = Plan.model_validate_json(row["plan"])
        jobs.append(
            dict(
                run_id=row["run_id"],
                operation=plan.operation,
                name=plan.export.name if plan.export else None,
                count=len(plan.episodes),
                protected=row["protected"],
                version=Version(version_id=row["id"], sha256=row["sha256"]),
            )
        )
    return dict(episodes=items, jobs=jobs)


def inspect_plan(db, project, body):
    candidates = {
        (e.version, e.result.work_id): e
        for e in episodes(db, project, [x.version.version_id for x in body.items])
    }
    try:
        rows = tuple(candidates[(item.version, item.work_id)] for item in body.items)
        return Plan(episodes=rows, action_limit=body.action_limit)
    except (ValueError, KeyError) as exc:
        raise Conflict("unavailable, changed or repeated episode") from exc


def load_report(db, project, ref):
    row = db.execute(
        """SELECT j.plan,j.report FROM dataset_jobs j JOIN batches b USING(project,run_id)
        JOIN versions v ON (v.project,v.id)=(b.project,b.version_id)
        WHERE j.project=%s AND v.id=%s AND v.sha256=%s AND v.state='ready' AND v.available
        AND j.report IS NOT NULL""",
        (project, ref.version_id, ref.sha256),
    ).fetchone()
    if not row:
        raise Missing
    return Plan.model_validate_json(row["plan"]), Report.model_validate_json(row["report"])


def details(db, project, actor, ref):
    member(db, project, actor)
    plan, report = load_report(db, project, ref)
    return dict(
        action_limit=plan.action_limit,
        export=plan.export,
        report=report,
        episodes=[card(e) for e in plan.episodes],
    )


def export_plan(db, project, body):
    plan, report = load_report(db, project, body.review)
    if plan.export:
        raise Conflict("expected a quality report")
    try:
        selected = Plan(
            episodes=tuple(plan.episodes[i] for i in body.indices),
            expected=tuple(
                report.checks[i].model_copy(update={"duplicate_of": None}) for i in body.indices
            ),
            export=body,
            action_limit=plan.action_limit,
        )
    except (IndexError, ValueError) as exc:
        raise Conflict("invalid, duplicate, mixed or failed selection") from exc
    check_families(db, project, selected)
    return selected


def check_families(db, project, plan):
    if not plan.export:
        return
    families = [
        c.parent_id or e.result.trajectory.trajectory_id
        for c, e in zip(plan.expected, plan.episodes, strict=True)
    ]
    if db.execute(
        """SELECT 1 FROM trajectory_labels WHERE project=%s AND split<>%s
                    AND (family=ANY(%s) OR fingerprint=ANY(%s)) LIMIT 1""",
        (project, plan.expected[0].split, families, [c.fingerprint for c in plan.expected]),
    ).fetchone():
        raise Conflict("parent or content crosses dataset splits")


def for_run(db, project, run_id):
    row = db.execute(
        "SELECT plan FROM dataset_jobs WHERE project=%s AND run_id=%s", (project, run_id)
    ).fetchone()
    return Plan.model_validate_json(row["plan"]) if row else None


def input_member(registry, project, auth, index, part, output):
    # The Pod may only read the exact members in its own assignment. Recheck after I/O.
    def identify():
        actor = auth()
        if not isinstance(actor, Pod):
            raise Denied
        with registry.database.session() as db, db.transaction():
            row = db.execute(
                """SELECT j.plan,r.created_by FROM instances i JOIN dataset_jobs j
                USING(project,run_id) JOIN runs r ON (r.project,r.id)=(j.project,j.run_id)
                WHERE i.project=%s AND i.pod_uid=%s AND i.valid_until>clock_timestamp()
                AND r.state='running'""",
                (project, actor.uid),
            ).fetchone()
            if not row:
                raise Denied
            user = User(row["created_by"])
            member(db, project, user, "write", finishing=True)
            return user, row["plan"]

    user, raw = identify()
    plan = Plan.model_validate_json(raw)
    if not 0 <= index < len(plan.episodes):
        raise Missing
    ep = plan.episodes[index]
    if not 0 <= part < len(ep.files()):
        raise Missing
    item = ep.files()[part]
    info = registry.inspect(project, user, ep.version.version_id)
    if info.version != ep.version or item not in info.manifest.members:
        raise Conflict("unbound dataset member")

    def verify():
        if identify() != (user, raw):
            raise Denied
        return user

    registry.read(project, verify, ep.version, info.manifest.members.index(item), output)


def check_result(plan, batch):
    if not plan:
        return
    files = {m.path: m.size for m in batch.attachments}
    if (
        batch != plan.batch(batch.binding, batch.attachments)
        or set(files) != ({"report.json", "dataset.zip"} if plan.export else {"report.json"})
        or not 0 < files["report.json"] <= 2**20
        or (plan.export and not files["dataset.zip"])
    ):
        raise Conflict("invalid dataset output")


def register(db, batch, labels, payload):
    project = batch.binding.project_id
    run = batch.binding.run_id
    plan = for_run(db, project, run)
    if plan:
        archive = next((m for m in batch.attachments if m.path == "dataset.zip"), None)
        try:
            report = Report.model_validate_json(payload)
            report.verify(plan, archive)
        except ValueError as exc:
            raise Conflict("invalid dataset report") from exc
        for e, c in zip(plan.episodes, report.checks, strict=True):
            if c.split:
                labels.append(
                    (
                        e.version.version_id,
                        e.result.work_id,
                        c.parent_id or e.result.trajectory.trajectory_id,
                        c.split,
                        c.fingerprint,
                    )
                )
        db.execute(
            "UPDATE dataset_jobs SET report=%s WHERE project=%s AND run_id=%s",
            (report.model_dump_json(), project, run),
        )
    if labels:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("families/" + project,))
        for version, work, family, split, fingerprint in labels:
            saved = db.execute(
                """INSERT INTO trajectory_labels AS existing VALUES (%s,%s,%s,%s,%s,%s)
              ON CONFLICT (project,version_id,work_id) DO UPDATE
              SET fingerprint=coalesce(existing.fingerprint, EXCLUDED.fingerprint)
              WHERE (existing.family,existing.split)=(EXCLUDED.family,EXCLUDED.split)
              AND (existing.fingerprint IS NULL OR existing.fingerprint=EXCLUDED.fingerprint)
              RETURNING family""",
                (project, version, work, family, split, fingerprint),
            ).fetchone()
            if not saved:
                raise Conflict("changed trajectory family or content")
        if plan:
            check_families(db, project, plan)
