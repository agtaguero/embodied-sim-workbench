"""Project-scoped read-back receipts. The publication trigger also covers the prior writer."""

MESSAGES = {
    "copy": "快照复制中，相关回收已暂停",
    "capacity": "保护卷空间不足，请复核预留",
    "mismatch": "原件、归档内容或清单不一致",
    "failed": "保护未完成，请核对运维记录",
    "abandoned": "本次保护已废弃，需要重新核验",
    "isolated": "隔离恢复待核验",
    "unverified": "目标站点需要重新核验保护范围",
}


def message(code):
    # Do not expose exception text, server paths or service details.
    return MESSAGES.get(code, MESSAGES["failed"]) if code else None


def summary(db, project):
    """The caller has checked membership in this project in the same transaction."""
    row = db.execute(
        """SELECT database_at, CASE WHEN max_age_seconds IS NOT NULL THEN
           database_at IS NULL OR database_at + max_age_seconds*interval '1 second' < clock_timestamp()
           END AS database_overdue, verified_point, issue FROM recovery_state"""
    ).fetchone()
    if not row:
        raise RuntimeError("missing recovery state")
    row["issue"] = message(row["issue"])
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
        item["reason"] = message(item["reason"])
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
