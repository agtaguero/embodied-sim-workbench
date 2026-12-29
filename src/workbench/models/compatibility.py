"""Separate a planned weight digest, a site binding and a completed run."""

from contracts.api import CreateRun
from workbench.benchmarks.protocols import required_protocols


def candidates(manifest_digest):
    """A single file's content SHA is not the manifest SHA used by a protocol."""
    return [
        dict(
            name=name,
            group=case["group"],
            task=case["task"],
            seed=case["seed"],
            weights=case["weights"],
        )
        for name, protocol in required_protocols().items()
        for case in protocol["cases"]
        if case["weights"] == manifest_digest
    ]


def history(db, project, version):
    """Only display policy results tied to this exact business version."""
    evidence = []
    for row in db.execute(
        """SELECT r.id,r.request,r.config_sha256,r.state,
          (SELECT count(*) FROM batches b WHERE (b.project,b.run_id)=(r.project,r.id)) AS batches,
          (SELECT jsonb_object_agg(reason, total) FROM (
              SELECT item->>'native_result' AS reason, count(*) AS total
              FROM batches b JOIN versions v ON (v.project,v.id)=(b.project,b.version_id)
              CROSS JOIN LATERAL jsonb_array_elements(v.batch::jsonb->'results') AS item
              WHERE (b.project,b.run_id)=(r.project,r.id) GROUP BY 1
          ) AS outcomes) AS outcomes,
          EXISTS(SELECT FROM native_jobs j WHERE (j.project,j.run_id)=(r.project,r.id)
          AND j.device AND NOT j.preparation AND j.phase='succeeded'
          AND j.released IS NOT NULL) AS released
        FROM runs r JOIN run_inputs i ON (i.project,i.run_id)=(r.project,r.id)
        WHERE i.project=%s AND i.version_id=%s ORDER BY r.id""",
        (project, version.version_id),
    ):
        cfg = CreateRun.model_validate_json(row["request"]).config
        if not cfg.policy or cfg.policy.weights != version or cfg.digest() != row["config_sha256"]:
            continue
        evidence.append(
            dict(
                run_id=row["id"],
                config=row["config_sha256"],
                task=cfg.task.version_id,
                protocol=cfg.protocol.version_id,
                state=row["state"],
                batches=row["batches"],
                released=row["released"],
                outcomes=row["outcomes"] or {},
            )
        )
    return evidence
