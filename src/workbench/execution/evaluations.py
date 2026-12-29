"""One transaction per submitted matrix. Results count only committed native observations."""

import json
from collections import defaultdict
from hashlib import sha256
from uuid import uuid4

from contracts.api import CreateRun
from contracts.api.evaluation import Choice
from contracts.artifacts import Batch
from workbench.access import Conflict, Denied, Missing, member
from workbench.benchmarks.evaluation import catalog, native, resolve
from workbench.execution import queue, runs


def _unavailable(db, site):
    # Every case in a profile uses the same version pins. Ask the submission
    # path for them once per profile, without expanding any scene inventories.
    dependencies = {}
    for profile in site.evaluations:
        case = profile.program.scenarios[0]
        choice = Choice(group=case.group, task=case.task, seed=case.seed, count=1)
        dependencies[profile.digest()] = {
            (ref.version_id, ref.sha256, kind) for ref, kind in runs.inputs(profile.request(choice))
        }
    ids = {key for refs in dependencies.values() for key, _, _ in refs}
    ready = {
        (row["id"], row["sha256"], row["kind"])
        for row in db.execute(
            """SELECT id,sha256,kind FROM versions WHERE project=%s AND id=ANY(%s)
               AND state='ready' AND available""",
            (site.inputs.project, sorted(ids)),
        )
    }
    return {
        digest: {"权重" if kind == "weights" else "配套材料" for _, _, kind in refs - ready}
        for digest, refs in dependencies.items()
        if not refs <= ready
    }


def benchmarks(db, project, actor, site):
    """Offer only selectable profiles. Submission still rechecks every pin under lock."""
    if not site or site.inputs.project != project:
        member(db, project, actor)
        return catalog(None)
    blocked = None
    try:
        member(db, project, actor, "write")
    except Denied:
        member(db, project, actor)
        blocked = "你在此项目中只有查看权限，发起评测需要编辑权限"
    except Conflict:
        blocked = "站点正在维护，暂不能发起评测"

    result = catalog(site)
    if not db.execute(
        "SELECT 1 FROM active_bindings WHERE project=%s AND template=%s FOR SHARE",
        (project, result["binding"]),
    ).fetchone():
        result["binding"] = None
        blocked = "当前评测配置未启用，请确认站点绑定后刷新"
    missing = _unavailable(db, site) if site.evaluations and not blocked else {}
    if not blocked and not missing:
        return result
    for benchmark in result["benchmarks"]:
        disabled = []
        for program in benchmark["programs"]:
            profiles = program["profiles"]
            program["profiles"] = []
            for profile in profiles:
                digest = profile["digest"]
                if blocked or digest in missing:
                    disabled.append(digest)
                else:
                    program["profiles"].append(profile)
        if disabled:
            reason = blocked
            if not reason:
                names = "、".join(sorted({name for d in disabled for name in missing[d]}))
                reason = f"{len(disabled)} 套配置缺少可用的{names}版本，请重新核验"
            benchmark["reason"] = "。".join(filter(None, (benchmark["reason"], reason)))
    return result


def enqueue(db, project, actor, key, body, site):
    subject = member(db, project, actor, "write")
    if not site or site.inputs.project != project:
        raise Missing
    selection = body.canonical_bytes().decode()
    created = db.execute(
        """INSERT INTO evaluation_sets(project,request_key,subject,selection)
        VALUES (%s,%s,%s,%s) ON CONFLICT(project,request_key) DO NOTHING""",
        (project, key, subject, selection),
    ).rowcount
    if not created:
        previous = db.execute(
            "SELECT subject,selection FROM evaluation_sets WHERE project=%s AND request_key=%s",
            (project, key),
        ).fetchone()
        if previous["selection"] != selection or previous["subject"] != subject:
            raise Conflict("evaluation key already bound")
        return dict(
            key=key,
            runs=[
                row["run_id"]
                for row in db.execute(
                    "SELECT run_id FROM evaluation_runs WHERE project=%s AND request_key=%s ORDER BY ordinal",
                    (project, key),
                )
            ],
        )
    try:
        plans = resolve(site, body)
    except ValueError as exc:
        raise Conflict("evaluation selection is unavailable or out of date") from exc
    ids = []
    for i, plan in enumerate(plans):
        run = queue.enqueue(
            db, project, actor, "evaluation-" + uuid4().hex, plan, site, body.interactive
        )
        db.execute(
            "INSERT INTO evaluation_runs VALUES (%s,%s,%s,%s)", (project, key, i, run.run_id)
        )
        ids.append(run.run_id)
    return dict(key=key, runs=ids)


def listing(db, project, actor, before, limit):
    member(db, project, actor)
    return db.execute(
        """SELECT e.seq,e.request_key AS key,e.submitted_at,
        e.selection::jsonb->>'benchmark' AS benchmark,
        count(*) jobs,count(*) FILTER(WHERE r.state='completed') AS completed,
        count(*) FILTER(WHERE r.state='cancelled') AS cancelled,
        count(*) FILTER(WHERE d.failure IS NOT NULL) AS failed
        FROM evaluation_sets e JOIN evaluation_runs j USING(project,request_key)
        JOIN runs r ON (r.project,r.id)=(j.project,j.run_id)
        JOIN dispatch d ON (d.project,d.run_id)=(j.project,j.run_id)
        WHERE e.project=%s AND e.seq<%s GROUP BY e.project,e.request_key
        ORDER BY e.seq DESC LIMIT %s""",
        (project, before, limit),
    ).fetchall()


def comparison_key(cfg, outcomes=()):
    # Exclude model, its normalization and launch files, never task/seed, action mapping,
    # benchmark runtime, scene identity, repeat count or start conditions.
    attrs = cfg.model_dump(mode="json")
    for role in attrs["participants"]:
        del role["launch_spec"]
    for k in ("weights", "normalization"):
        del attrs["policy"][k]
    # Protocol programs are immutable content, even under a different registry ID.
    for k in ("task", "environment", "protocol"):
        attrs[k] = attrs[k]["sha256"]
    for work in attrs["work"]:
        work["initial_condition"] = work["initial_condition"]["sha256"]
    del attrs["evaluation"]["retain"]
    if cfg.evaluation.benchmark == "robotwin":
        # An identical seed-search rule need not accept the same native scenes.
        attrs["accepted_seeds"] = [m.native_seed for m in outcomes]
    return sha256(json.dumps(attrs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def summarize(runs):
    groups = defaultdict(list)
    rows = []
    for item, cfg, outcomes in runs:
        valid = len(outcomes)
        if (
            not cfg.evaluation
            or cfg.evaluation.benchmark != item["benchmark"]
            or valid > len(cfg.work)
            or cfg.evaluation.vectorized
            and valid not in (0, len(cfg.work))
            or any(m is None for m in outcomes)
        ):
            raise Conflict("invalid stored native measurement")
        case = cfg.evaluation.scenario
        row = dict(
            **item,
            group=case.group,
            task=case.task,
            seed=case.seed,
            maximum=case.repetitions,
            weights=cfg.policy.weights,
            protocol=cfg.protocol.sha256,
            comparison=comparison_key(cfg, outcomes),
            requested=len(cfg.work),
            valid=valid,
            missing=len(cfg.work) - valid,
            vectorized=cfg.evaluation.vectorized,
            screened=sum(m.screened or 0 for m in outcomes),
            successes=sum(int(m.success) for m in outcomes),
            score_sum=sum(m.score for m in outcomes),
            seconds=sum(m.seconds for m in outcomes),
        )
        row.update(
            native_failures=valid - row["successes"],
            success_rate=row["successes"] / valid if valid else None,
            mean_score=row["score_sum"] / valid if valid else None,
        )
        rows.append(row)
        groups[case.group, cfg.policy.weights.sha256, case.seed].append(row)
    totals = []
    for (group, weights, seed), items in groups.items():
        valid = sum(i["valid"] for i in items)
        requested = sum(i["requested"] for i in items)
        # Report observed episode means. Unrun cases and interrupted attempts are never failures.
        totals.append(
            dict(
                group=group,
                weights=weights,
                seed=seed,
                tasks=len(items),
                requested=requested,
                valid=valid,
                missing=requested - valid,
                native_failures=sum(i["native_failures"] for i in items),
                success_rate=sum(i["successes"] for i in items) / valid if valid else None,
                mean_score=sum(i["score_sum"] for i in items) / valid if valid else None,
            )
        )
    try:
        return dict(runs=rows, groups=totals, native=native(rows))
    except ValueError as exc:
        raise Conflict("invalid native task matrix") from exc


def report(db, project, actor, key):
    member(db, project, actor)
    data = db.execute(
        """SELECT e.selection::jsonb->>'benchmark' AS benchmark,
        j.run_id,r.request,r.state,d.failure,d.paused,
        ARRAY(SELECT v.batch FROM batches b JOIN versions v
          ON (v.project,v.id)=(b.project,b.version_id)
          WHERE (b.project,b.run_id)=(j.project,j.run_id) ORDER BY b.batch_index) AS batches
        FROM evaluation_sets e JOIN evaluation_runs j USING(project,request_key)
        JOIN runs r ON (j.project,j.run_id)=(r.project,r.id)
        JOIN dispatch d ON (j.project,j.run_id)=(d.project,d.run_id)
        WHERE j.project=%s AND j.request_key=%s ORDER BY j.ordinal""",
        (project, key),
    ).fetchall()
    if not data:
        raise Missing

    def read(row):
        cfg = CreateRun.model_validate_json(row.pop("request")).config
        outcomes = [
            result.measurement
            for body in row.pop("batches")
            for result in Batch.model_validate_json(body).results
        ]
        return row, cfg, outcomes

    return dict(key=key, benchmark=data[0]["benchmark"], **summarize(read(row) for row in data))
