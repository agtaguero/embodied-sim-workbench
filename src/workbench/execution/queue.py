"""Durable intent, ordering and scheduling decisions. Call inside a short transaction."""

from contracts.api import Manifest
from workbench.access import Conflict, Missing, member
from workbench.execution import runs
from workbench.execution.inspection import valid_cpu

PENDING = """SELECT id FROM versions WHERE project=%s AND state IN ('pending','discarding')
 AND batch IS NOT NULL AND batch::jsonb->'binding'->>'run_id'=%s ORDER BY id"""
LIVE = "SELECT * FROM native_jobs WHERE project=%s AND run_id=%s AND released IS NULL"


def enqueue(db, project, actor, key, request, site, interactive=False, *, dataset=None):
    if project != site.inputs.project:
        raise Conflict("project not enabled")
    member(db, project, actor, "write")
    if site.evaluation_only and not request.config.evaluation:
        raise Conflict("only installed evaluations are enabled")
    if not db.execute(
        "SELECT 1 FROM active_bindings WHERE project=%s AND template=%s FOR SHARE",
        (project, site.digest()),
    ).fetchone():
        raise Conflict("inactive execution binding")
    gpu = bool(request.requirements.gpus)
    if gpu:
        if site.native(request):
            interactive = request.config.action_source == "operator"
        try:
            site.retained(request)
        except ValueError as exc:
            raise Conflict("unknown execution binding") from exc
    elif not valid_cpu(site, request, dataset):
        raise Conflict("unknown CPU recipe")
    run = runs.create(db, project, actor, key, request, result_sources=dataset is not None)
    ident = (project, run.run_id)
    if dataset:
        if gpu or interactive:
            raise Conflict("dataset jobs require the background CPU lane")
        db.execute(
            """INSERT INTO dataset_jobs(project,run_id,plan) VALUES (%s,%s,%s)
                      ON CONFLICT DO NOTHING""",
            (*ident, dataset.model_dump_json()),
        )
    elif not gpu:
        row = db.execute(
            "SELECT manifest,external_entry FROM versions WHERE project=%s AND id=%s",
            (project, request.sources[0].version_id),
        ).fetchone()
        files = Manifest.model_validate_json(row["manifest"]).members
        if row["external_entry"] or len(files) != 1 or not 0 < files[0].size <= 2**20:
            raise Conflict("expected one uploaded file of 1 byte to 1 MiB")
    created = db.execute(
        """INSERT INTO dispatch(project,run_id,site,gpu,interactive,ready_at)
        VALUES (%s,%s,%s,%s,%s,CASE WHEN %s THEN NULL ELSE clock_timestamp() END)
        ON CONFLICT DO NOTHING""",
        (*ident, site.model_dump_json(), gpu, interactive, gpu),
    )
    if not created.rowcount:
        prior = db.execute(
            "SELECT interactive FROM dispatch WHERE project=%s AND run_id=%s", ident
        ).fetchone()
        if prior["interactive"] != interactive:
            raise Conflict("priority already bound")
    elif not gpu:
        db.execute("UPDATE preparations SET pending=false WHERE project=%s AND run_id=%s", ident)
    return run


def command(db, key, actor, action):
    member(db, key[0], actor, "write", finishing=action == "pause")
    row = db.execute(
        """SELECT r.state,d.* FROM runs r JOIN dispatch d
         ON (d.project,d.run_id)=(r.project,r.id) WHERE r.project=%s AND r.id=%s FOR UPDATE""",
        key,
    ).fetchone()
    if not row:
        raise Missing
    if row["state"] not in ("preparing", "running"):
        raise Conflict("not an active run")
    if action == "pause":
        db.execute("UPDATE dispatch SET paused=true WHERE project=%s AND run_id=%s", key)
    elif action in ("retry", "resume"):
        if db.execute(LIVE, key).fetchone() or db.execute(PENDING, key).fetchone():
            raise Conflict("inspect active attempt or pending submission first")
        if (
            action == "retry"
            and not row["failure"]
            or action == "resume"
            and (row["failure"] or not row["paused"])
        ):
            raise Conflict("check failure before retrying")
        db.execute(
            """UPDATE dispatch SET paused=false,failure=NULL,yielding=NULL,
                 ready_at=CASE WHEN ready_at IS NOT NULL THEN clock_timestamp() END
                 WHERE project=%s AND run_id=%s""",
            key,
        )
    else:
        raise Conflict("unknown command")


def candidate(db, lane, aging, *, project=None):
    # Aged jobs outrank even interactive ones. Never age before preparation.
    return db.execute(
        """SELECT d.*,p.pending,clock_timestamp()-d.ready_at AS waited,
          d.ready_at <= now()-make_interval(secs=>%s) AS aged
        FROM dispatch d JOIN runs r ON (r.project,r.id)=(d.project,d.run_id)
        JOIN preparations p ON (p.project,p.run_id)=(d.project,d.run_id)
        WHERE r.state='preparing' AND NOT d.paused AND d.failure IS NULL
        AND (%s::text IS NULL OR d.project=%s)
        AND (CASE WHEN p.pending THEN 'prepare' WHEN d.gpu THEN 'device' ELSE 'cpu' END)=%s
        AND NOT EXISTS (SELECT FROM native_jobs j WHERE (j.project,j.run_id)=(d.project,d.run_id)
                        AND j.released IS NULL)
        ORDER BY aged DESC NULLS LAST,CASE WHEN d.ready_at > now()-make_interval(secs=>%s)
              THEN d.interactive END DESC NULLS LAST, d.ready_at,d.seq
        LIMIT 1 FOR UPDATE OF r,d,p SKIP LOCKED""",
        (aging, project, project, lane, aging),
    ).fetchone()


def boundary(db, key, device, aging, *, constraint=None):
    row = db.execute(
        "SELECT * FROM dispatch WHERE project=%s AND run_id=%s FOR UPDATE", key
    ).fetchone()
    gate = db.execute("SELECT * FROM admission FOR SHARE").fetchone()
    reason = None
    if row["paused"]:
        reason = "paused"
    elif gate["mode"] != "open":
        reason = "maintenance"
    elif device and gate["window_id"]:
        reason = "window"
    elif constraint:
        reason = constraint
    elif device:
        ahead = candidate(db, "device", aging, project=key[0])
        if ahead and (ahead["aged"] or ahead["interactive"] and not row["interactive"]):
            reason = "priority"
    if row["yielding"] != reason:
        db.execute("UPDATE dispatch SET yielding=%s WHERE project=%s AND run_id=%s", (reason, *key))
    return reason


def finish(db, key, preparation, outcome):
    if db.execute(PENDING, key).fetchone():
        failure = "pending-upload"
    elif outcome in (
        "succeeded",
        "paused",
        "priority",
        "maintenance",
        "window",
        "cancelled",
        "device",
        "capacity",
    ):
        failure = None
    elif outcome in ("missing-input", "missing-image") and not preparation:
        # Only reprepare on a confirmed miss. Avoid infinite repair loops.
        misses = db.execute(
            """SELECT count(*) AS n FROM native_jobs WHERE project=%s AND run_id=%s
           AND phase IN ('missing-input','missing-image')""",
            key,
        ).fetchone()["n"]
        failure = outcome if misses > 1 else None
    else:
        failure = outcome
    db.execute(
        """UPDATE dispatch d SET yielding=NULL,failure=%s,
        ready_at=CASE WHEN NOT p.pending THEN clock_timestamp() END
        FROM preparations p WHERE (p.project,p.run_id)=(d.project,d.run_id)
        AND d.project=%s AND d.run_id=%s""",
        (failure, *key),
    )


def listing(db, project, actor, before, limit):
    member(db, project, actor)
    return db.execute(
        """SELECT d.seq,d.run_id,d.gpu,d.paused,d.failure,d.yielding,r.state,r.request::jsonb->'config'->>'action_source' AS action_source,
        r.request::jsonb#>>'{config,evaluation,benchmark}' AS benchmark,
        r.request::jsonb#>>'{config,evaluation,scenario,task}' AS scenario_task,
        r.request::jsonb#>>'{config,evaluation,scenario,group}' AS scenario_group,
        e.request_key AS evaluation_key,
        j.phase,d.ready_at,r.request::jsonb->'config'->'work'->0->>'work_id' AS work_id FROM dispatch d JOIN runs r ON (d.project,d.run_id)=(r.project,r.id)
        LEFT JOIN evaluation_runs e ON (e.project,e.run_id)=(d.project,d.run_id)
        LEFT JOIN native_jobs j ON (j.project,j.run_id)=(d.project,d.run_id) AND j.released IS NULL
        WHERE d.project=%s AND d.seq<%s ORDER BY d.seq DESC LIMIT %s""",
        (project, before, limit),
    ).fetchall()


def status(db, key, actor):
    member(db, key[0], actor)
    row = db.execute(
        """SELECT d.gpu,d.paused,d.failure,d.yielding,d.ready_at,p.pending,a.mode,
          (a.window_id IS NOT NULL) AS window
        FROM dispatch d JOIN preparations p USING(project,run_id) CROSS JOIN admission a
        WHERE d.project=%s AND d.run_id=%s""",
        key,
    ).fetchone()
    if not row:
        raise Missing
    row["attempts"] = db.execute(
        """SELECT attempt,preparation,phase,started,released,job_name,
          job_uid,pod_uid,details->'log' AS log FROM native_jobs WHERE project=%s AND run_id=%s
          ORDER BY started DESC LIMIT 20""",
        key,
    ).fetchall()
    row["uploads"] = [r["id"] for r in db.execute(PENDING, key)]
    return row
