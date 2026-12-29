"""Default selection and project-scoped receipts. Replication belongs to tools/recovery."""


def selection(db, batch, version):
    if batch is None:
        # User-uploaded local resources and weights. Public catalog registrations
        # bypass this path and are opt-in.
        return True, False
    binding = batch.binding
    source = db.execute(
        """SELECT request::jsonb->'config'->>'action_source' AS source
           FROM runs WHERE project=%s AND id=%s""",
        (binding.project_id, binding.run_id),
    ).fetchone()["source"]
    native = any(r.source.version == version for r in batch.results)
    evidence = native and source == "policy"
    return source == "operator" or evidence, evidence


def summary(db, project):
    """The caller has checked membership in this project in the same transaction."""
    row = db.execute(
        """SELECT database_at, CASE WHEN max_age_seconds IS NOT NULL THEN
           database_at IS NULL OR database_at + max_age_seconds*interval '1 second' < clock_timestamp()
           END AS database_overdue, verified_point, issue FROM recovery_state"""
    ).fetchone()
    if not row:
        raise RuntimeError("missing recovery state")
    if row["database_at"]:
        row["database_at"] = row["database_at"].isoformat()
    rows = db.execute(
        """SELECT v.id AS version_id,v.sha256,v.available,v.protected,v.evidence_only,
           c.checked_at,c.reason FROM versions v LEFT JOIN protection_checks c
           ON (v.project,v.id,v.sha256,v.protection_epoch)=(c.project,c.version_id,c.sha256,c.epoch)
           WHERE v.project=%s AND v.state IN ('ready','hidden') ORDER BY v.id""",
        (project,),
    )
    versions = []
    for item in rows:
        selected = item.pop("protected")
        available = item.pop("available")
        evidence = item.pop("evidence_only")
        if not selected:
            state = "unprotected"
        elif not available or item["reason"]:
            state = "incomplete"
            if not available:
                item["reason"] = "原件不可用，请复核版本和摘要"
        elif item["checked_at"]:
            state = "protected"
        else:
            state = "pending"
        if evidence and not item["reason"]:
            item["reason"] = "仅保护评测证据，不含普通录像"
        if item["checked_at"]:
            item["checked_at"] = item["checked_at"].isoformat()
        versions.append(dict(item, state=state))
    return dict(row, versions=versions)
