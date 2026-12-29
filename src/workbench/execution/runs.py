"""Project requests, prepared inputs and the single transaction that advances a run."""

from uuid import uuid4

from contracts import Version
from contracts.api import CreateRun, Manifest, Run, Submission
from contracts.api.trial import Trial
from contracts.artifacts import Batch
from contracts.artifacts.evaluation import check_record, check_results
from contracts.execution import Assignment
from contracts.trajectory import Sidecar
from workbench.access import Conflict, Denied, Missing, instance, member
from workbench.datasets import service as datasets
from workbench.execution.batches import check_batch


def inputs(request, result_sources=False):
    config = request.config
    yield config.task, "material"
    yield config.protocol, "material"
    yield config.environment, "material"
    for participant in config.participants:
        yield participant.launch_spec, "material"
    for item in config.work:
        yield item.initial_condition, "material"
    if config.policy:
        yield config.policy.normalization, "material"
        yield config.policy.weights, "weights"
    for source in request.sources:
        yield source, "result" if result_sources else "material"


def submissions(db, project, run_id):
    rows = db.execute(
        """SELECT v.id,v.sha256,v.batch,v.state,b.batch_sha256
        FROM batches b JOIN versions v ON (v.project,v.id)=(b.project,b.version_id)
        WHERE b.project=%s AND b.run_id=%s ORDER BY b.batch_index""",
        (project, run_id),
    )
    return tuple(
        Submission(
            version=Version(version_id=row["id"], sha256=row["sha256"]),
            batch=Batch.model_validate_json(row["batch"]),
            sha256=row["batch_sha256"],
            attachment_state=row["state"],
        )
        for row in rows
    )


def snapshot(db, project, run_id):
    row = db.execute(
        "SELECT * FROM runs WHERE project=%s AND id=%s FOR SHARE", (project, run_id)
    ).fetchone()
    if not row:
        raise Missing
    return Run(
        run_id=run_id,
        request=CreateRun.model_validate_json(row["request"]),
        config_sha256=row["config_sha256"],
        state=row["state"],
        next_work_id=row["next_work_id"],
        results=submissions(db, project, run_id),
    )


def create(db, project, actor, key, request: CreateRun, *, result_sources=False):
    subject = member(db, project, actor, "write")
    run_id = uuid4().hex
    body = request.canonical_bytes().decode()
    created = db.execute(
        """INSERT INTO runs
        (project,id,request_key,created_by,request,config_sha256,state,next_work_id)
        VALUES (%s,%s,%s,%s,%s,%s,'preparing',%s)
        ON CONFLICT (project,request_key) DO NOTHING""",
        (
            project,
            run_id,
            key,
            subject,
            body,
            request.config.digest(),
            request.config.work[0].work_id,
        ),
    )
    if not created.rowcount:
        existing = db.execute(
            "SELECT id,request FROM runs WHERE project=%s AND request_key=%s", (project, key)
        ).fetchone()
        if existing["request"] != body:
            raise Conflict("request key already bound")
        return snapshot(db, project, existing["id"])

    for ref, kind in sorted(
        set(inputs(request, result_sources)), key=lambda entry: entry[0].version_id
    ):
        row = db.execute(
            """SELECT id FROM versions WHERE project=%s AND id=%s AND sha256=%s
                 AND kind=%s AND state='ready' AND available FOR SHARE""",
            (project, ref.version_id, ref.sha256, kind),
        ).fetchone()
        if not row:
            raise Conflict("unavailable input version or wrong input type")
        db.execute("INSERT INTO run_inputs VALUES (%s,%s,%s)", (project, run_id, ref.version_id))
    db.execute("INSERT INTO preparations(project,run_id) VALUES (%s,%s)", (project, run_id))
    return snapshot(db, project, run_id)


def cancel(db, project, actor, run_id):
    subject = member(db, project, actor, "write", finishing=True)
    db.execute(
        """UPDATE runs SET state=CASE WHEN state='preparing' AND NOT EXISTS (
        SELECT 1 FROM native_jobs j WHERE j.project=runs.project AND j.run_id=runs.id
        AND j.released IS NULL) THEN 'cancelled'
        ELSE 'cancelling' END,cancelled_by=%s WHERE project=%s AND id=%s
        AND state IN ('preparing','running')""",
        (subject, project, run_id),
    )
    db.execute(
        "UPDATE preparations SET pending=false WHERE project=%s AND run_id=%s", (project, run_id)
    )
    return snapshot(db, project, run_id)


def native_recipe(db, binding, request):
    if not request.requirements.gpus or request.config.action_source not in ("script", "operator"):
        return None
    row = db.execute(
        "SELECT site FROM dispatch WHERE project=%s AND run_id=%s",
        (binding.project_id, binding.run_id),
    ).fetchone()
    if not row:
        return None
    native = Trial.model_validate_json(row["site"]).native(request)
    if not native:
        raise Conflict("unbound production result")
    return native.recipe


def check_submission(db, project, actor, batch: Batch, upload_id):
    run = instance(db, project, actor, batch.binding)
    if run["state"] != "running":
        raise Conflict("run not accepting submissions")
    request = CreateRun.model_validate_json(run["request"])
    task = Assignment(
        schema_version="execution/1", kind="task", binding=batch.binding, config=request.config
    )
    history = submissions(db, project, run["id"])
    try:
        committed = tuple(s.batch for s in history)
        new = check_batch(task, committed, batch, cancelled=False)
        if new:
            check_results(task.config, committed, batch)
    except ValueError as exc:
        raise Conflict(str(exc)) from exc
    if not new:
        raise Conflict("batch already bound to another upload")
    datasets.check_result(datasets.for_run(db, project, run["id"]), batch)
    if recipe := native_recipe(db, batch.binding, request):
        row = batch.results[0]
        paths = {m.path for m in batch.attachments if m.size}
        required = {"demo-0." + ext for ext in ("json", "npz", "mp4", "hdf5")}
        allowed = {"success"}
        if recipe.benchmark == "libero":
            allowed.update(("operator_stop", "step_limit", "time_limit"))
        else:
            required.add("generator.log")
            allowed.add("native_failure")
        if (
            len(batch.results) != 1
            or not row.trajectory
            or row.source.member.path != "demo-0.hdf5"
            or not required.issubset(paths)
            or row.native_result not in allowed
            or row.steps > recipe.limit
            or (row.termination == "terminated") != (row.native_result == "success")
            or (row.native_result == "step_limit" and row.steps != recipe.limit)
        ):
            raise Conflict("incomplete native demonstration")
    generated = Manifest.from_batch(batch).version(upload_id)
    offset = sum(len(entry.batch.results) for entry in history)
    for index, result in enumerate(batch.results, offset):
        source = result.source
        # Live runs produce a native score or recording in this very transaction.
        if (
            not request.sources
            and source.version == generated
            and source.member in batch.attachments
        ):
            if (source.episode, source.first_step, source.stop_step) != (index, 0, result.steps):
                raise Conflict("inconsistent generated source")
            continue
        if source.version not in request.sources:
            raise Denied
        row = db.execute(
            """SELECT manifest FROM versions WHERE project=%s AND id=%s
             AND available AND sha256=%s AND state IN ('ready','hidden') FOR SHARE""",
            (project, source.version.version_id, source.version.sha256),
        ).fetchone()
        if not row or source.member not in Manifest.model_validate_json(row["manifest"]).members:
            raise Conflict("native source does not match input")
    return actor.uid


def check_native_document(db, batch, result, payload):
    row = db.execute(
        "SELECT request FROM runs WHERE project=%s AND id=%s",
        (batch.binding.project_id, batch.binding.run_id),
    ).fetchone()
    config = CreateRun.model_validate_json(row["request"]).config
    try:
        check_record(payload, batch, result, config)
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise Conflict("invalid native evaluation document") from exc


def check_sidecar(db, batch, result, payload):
    row = db.execute(
        "SELECT request FROM runs WHERE project=%s AND id=%s",
        (batch.binding.project_id, batch.binding.run_id),
    ).fetchone()
    request = CreateRun.model_validate_json(row["request"])
    layout = request.config.layout
    try:
        sidecar = Sidecar.model_validate_json(payload)
        sidecar.check_binding(result.trajectory, batch.binding.config_sha256, layout, result.steps)
    except ValueError as exc:
        raise Conflict("invalid trajectory sidecar") from exc
    if result.source.stop_step - result.source.first_step != result.steps:
        raise Conflict("native interval differs from trajectory")
    recipe = native_recipe(db, batch.binding, request)
    if recipe and (
        sidecar.parent_id != recipe.parent
        or sidecar.split != recipe.split
        or sidecar.processing_version != recipe.benchmark + "-native-v1"
        or (recipe.benchmark == "libero") != bool(sidecar.terminal)
    ):
        raise Conflict("unexpected production lineage")
    if request.config.evaluation and (
        sidecar.parent_id
        or not sidecar.terminal
        or sidecar.split != "eval"
        or sidecar.processing_version != request.config.evaluation.benchmark + "-eval-v1"
    ):
        raise Conflict("invalid evaluation trajectory lineage")
    attachments = set(batch.attachments)
    for obs in [sidecar.terminal, *(f.post for f in sidecar.frames)]:
        if obs and (
            len(obs.state) != len(layout.state)
            or len(obs.images) != len(layout.cameras)
            or not attachments.issuperset(obs.images)
        ):
            raise Conflict("incomplete post-observation")
    return sidecar


def commit_batch(db, project, version_id, batch):
    db.execute(
        "INSERT INTO batches VALUES (%s,%s,%s,%s,%s)",
        (project, batch.binding.run_id, batch.batch_index, version_id, batch.digest()),
    )
    db.execute(
        "UPDATE runs SET next_work_id=%s,state=%s WHERE project=%s AND id=%s",
        (
            batch.next_work_id,
            "running" if batch.next_work_id else "completed",
            project,
            batch.binding.run_id,
        ),
    )
